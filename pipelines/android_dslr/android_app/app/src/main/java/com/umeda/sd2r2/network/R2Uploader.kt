package com.umeda.sd2r2.network

import android.content.Context
import android.os.Build
import android.util.Base64
import com.umeda.sd2r2.data.R2Settings
import com.umeda.sd2r2.data.UploadDao
import com.umeda.sd2r2.data.UploadRecordEntity
import com.umeda.sd2r2.domain.MediaClassifier
import com.umeda.sd2r2.domain.ScannedMediaItem
import com.umeda.sd2r2.network.AwsSigV4Signer.toHex
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.io.InputStream
import java.util.concurrent.TimeUnit

data class CompletedPart(
    val partNumber: Int,
    val etag: String,
    val md5Hex: String,
)

/**
 * Streams files directly from SD Card (DocumentFile InputStream) to Cloudflare R2
 * using 16 MB chunks, with zero local internal-storage staging and resumable multipart checkpoints.
 */
class R2Uploader(
    private val context: Context,
    private val uploadDao: UploadDao,
) {
    private val client = OkHttpClient.Builder()
        .connectTimeout(30, TimeUnit.SECONDS)
        .writeTimeout(180, TimeUnit.SECONDS)
        .readTimeout(120, TimeUnit.SECONDS)
        .retryOnConnectionFailure(true)
        .build()

    suspend fun uploadItem(
        settings: R2Settings,
        item: ScannedMediaItem,
        onBytesSent: (bytesSentForItem: Long) -> Unit,
    ): String = withContext(Dispatchers.IO) {
        val existing = uploadDao.findByFingerprint(item.fingerprint)
        if (existing?.status == "uploaded") {
            onBytesSent(item.sizeBytes)
            return@withContext existing.etag.orEmpty()
        }

        val initialEntity = existing?.copy(
            status = "in_progress",
            errorMessage = null,
            updatedAt = System.currentTimeMillis(),
        ) ?: UploadRecordEntity(
            fingerprint = item.fingerprint,
            relativePath = item.relativePath,
            filename = item.filename,
            mediaType = item.mediaType.pathSegment,
            sizeBytes = item.sizeBytes,
            lastModified = item.lastModified,
            r2Key = item.r2Key,
            status = "in_progress",
        )
        uploadDao.upsert(initialEntity)

        val etag = if (item.sizeBytes <= MULTIPART_CHUNK_SIZE) {
            uploadSinglePut(settings, item, onBytesSent)
        } else {
            uploadMultipartResumable(settings, item, existing, onBytesSent)
        }

        uploadDao.markFinished(
            fingerprint = item.fingerprint,
            status = "uploaded",
            etag = etag,
            errorMessage = null,
        )
        etag
    }

    private fun buildObjectUrl(settings: R2Settings, r2Key: String, query: String = ""): String {
        val base = settings.endpointUrl.trimEnd('/')
        val encodedKey = AwsSigV4Signer.encodePath(r2Key.trimStart('/'))
        val q = if (query.isNotEmpty()) "?$query" else ""
        return "$base/${settings.bucket}/$encodedKey$q"
    }

    private fun buildCustomMetadataHeaders(item: ScannedMediaItem, isMultipart: Boolean): Map<String, String> {
        val rawDevice = "${Build.MANUFACTURER}-${Build.MODEL}".replace(" ", "_")
        val safeDevice = rawDevice.replace(Regex("[^A-Za-z0-9._-]"), "_").ifBlank { "android" }
        val map = linkedMapOf(
            "x-amz-meta-source-device" to safeDevice,
            "x-amz-meta-original-path" to AwsSigV4Signer.awsUriEncode(item.relativePath),
            "x-amz-meta-captured-at" to MediaClassifier.formatIsoUtc(item.lastModified),
        )
        if (isMultipart) {
            map["x-amz-meta-part-size"] = MULTIPART_CHUNK_SIZE.toString()
        }
        return map
    }

    private fun uploadSinglePut(
        settings: R2Settings,
        item: ScannedMediaItem,
        onBytesSent: (Long) -> Unit,
    ): String {
        val bytes = context.contentResolver.openInputStream(item.uri)?.use { it.readBytes() }
            ?: throw IOException("SDカードからファイルを読み込めません: ${item.relativePath}")

        val sha256Hex = AwsSigV4Signer.sha256Hex(bytes)
        val md5Bytes = AwsSigV4Signer.md5Bytes(bytes)
        val md5Base64 = Base64.encodeToString(md5Bytes, Base64.NO_WRAP)
        val expectedEtag = md5Bytes.toHex()

        val url = buildObjectUrl(settings, item.r2Key)
        val rawHeaders = LinkedHashMap<String, String>().apply {
            put("Content-Type", "application/octet-stream")
            put("Content-MD5", md5Base64)
            putAll(buildCustomMetadataHeaders(item, isMultipart = false))
        }
        val signedHeaders = AwsSigV4Signer.signHeaders(
            method = "PUT",
            url = url,
            headers = rawHeaders,
            payloadSha256Hex = sha256Hex,
            accessKeyId = settings.accessKeyId,
            secretAccessKey = settings.secretAccessKey,
        )

        val reqBuilder = Request.Builder()
            .url(url)
            .put(bytes.toRequestBody("application/octet-stream".toMediaType()))
        signedHeaders.forEach { (k, v) -> reqBuilder.header(k, v) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            if (!resp.isSuccessful) {
                throw IOException("R2 PUT 失敗 (${resp.code}): ${resp.body?.string().orEmpty()}")
            }
            val remoteEtag = resp.header("ETag")?.trim('"') ?: ""
            if (remoteEtag.isNotEmpty() && !remoteEtag.equals(expectedEtag, ignoreCase = true)) {
                throw IOException("ETag不一致: local=$expectedEtag, remote=$remoteEtag")
            }
            onBytesSent(bytes.size.toLong())
            return remoteEtag.ifEmpty { expectedEtag }
        }
    }

    private suspend fun uploadMultipartResumable(
        settings: R2Settings,
        item: ScannedMediaItem,
        existingRecord: UploadRecordEntity?,
        onBytesSent: (Long) -> Unit,
        allowResetOnStaleUpload: Boolean = true,
    ): String {
        val completedMap = parseCompletedParts(existingRecord?.completedPartsJson).associateBy { it.partNumber }.toMutableMap()
        val uploadId = existingRecord?.multipartUploadId?.takeIf { it.isNotBlank() }
            ?: initiateMultipartUpload(settings, item).also { newId ->
                uploadDao.updateMultipartCheckpoint(item.fingerprint, newId, serializeCompletedParts(completedMap.values.toList()))
            }

        val buffer = ByteArray(MULTIPART_CHUNK_SIZE)
        var partNumber = 1
        var totalSent = 0L

        try {
            context.contentResolver.openInputStream(item.uri)?.use { input ->
                while (true) {
                    currentCoroutineContext().ensureActive()
                    val bytesRead = readFully(input, buffer)
                    if (bytesRead <= 0) break

                    val alreadyDone = completedMap[partNumber]
                    if (alreadyDone != null) {
                        totalSent += bytesRead
                        onBytesSent(totalSent)
                        partNumber++
                        continue
                    }

                    val partMd5Bytes = AwsSigV4Signer.md5Bytes(buffer, 0, bytesRead)
                    val partEtag = uploadPart(
                        settings = settings,
                        r2Key = item.r2Key,
                        uploadId = uploadId,
                        partNumber = partNumber,
                        data = buffer,
                        length = bytesRead,
                        md5Bytes = partMd5Bytes,
                    )

                    completedMap[partNumber] = CompletedPart(
                        partNumber = partNumber,
                        etag = partEtag,
                        md5Hex = partMd5Bytes.toHex(),
                    )
                    uploadDao.updateMultipartCheckpoint(
                        item.fingerprint,
                        uploadId,
                        serializeCompletedParts(completedMap.values.sortedBy { it.partNumber }),
                    )

                    totalSent += bytesRead
                    onBytesSent(totalSent)
                    partNumber++
                }
            } ?: throw IOException("SDカードからファイルを読み込めません: ${item.relativePath}")
        } catch (stale: StaleMultipartUploadException) {
            if (!allowResetOnStaleUpload) throw stale
            uploadDao.clearMultipartCheckpoint(item.fingerprint)
            return uploadMultipartResumable(
                settings = settings,
                item = item,
                existingRecord = null,
                onBytesSent = onBytesSent,
                allowResetOnStaleUpload = false,
            )
        }

        val sortedParts = completedMap.values.sortedBy { it.partNumber }
        if (sortedParts.isEmpty()) {
            throw IOException("送信可能なパートがありません: ${item.relativePath}")
        }
        val remoteEtag = completeMultipartUpload(settings, item.r2Key, uploadId, sortedParts)
        val expectedMultipartEtag = AwsSigV4Signer.computeMultipartEtag(
            sortedParts.map { AwsSigV4Signer.hexToBytes(it.md5Hex) },
        )
        if (remoteEtag.isNotEmpty() && !remoteEtag.equals(expectedMultipartEtag, ignoreCase = true)) {
            throw IOException("Multipart ETag不一致: local=$expectedMultipartEtag, remote=$remoteEtag")
        }
        return remoteEtag.ifEmpty { expectedMultipartEtag }
    }

    private fun initiateMultipartUpload(settings: R2Settings, item: ScannedMediaItem): String {
        val url = buildObjectUrl(settings, item.r2Key, query = "uploads")
        val emptySha = AwsSigV4Signer.sha256Hex(ByteArray(0))
        val headers = LinkedHashMap<String, String>().apply {
            put("Content-Type", "application/octet-stream")
            putAll(buildCustomMetadataHeaders(item, isMultipart = true))
        }
        val signed = AwsSigV4Signer.signHeaders(
            method = "POST",
            url = url,
            headers = headers,
            payloadSha256Hex = emptySha,
            accessKeyId = settings.accessKeyId,
            secretAccessKey = settings.secretAccessKey,
        )
        val reqBuilder = Request.Builder().url(url).post(ByteArray(0).toRequestBody(null))
        signed.forEach { (k, v) -> reqBuilder.header(k, v) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw IOException("Multipart 開始失敗 (${resp.code}): $body")
            }
            val match = Regex("<UploadId>(.*?)</UploadId>").find(body)
                ?: throw IOException("UploadId を解析できませんでした: $body")
            return match.groupValues[1]
        }
    }

    private fun uploadPart(
        settings: R2Settings,
        r2Key: String,
        uploadId: String,
        partNumber: Int,
        data: ByteArray,
        length: Int,
        md5Bytes: ByteArray,
    ): String {
        val encodedUploadId = AwsSigV4Signer.awsUriEncode(uploadId)
        val url = buildObjectUrl(settings, r2Key, query = "partNumber=$partNumber&uploadId=$encodedUploadId")
        val sha256Hex = AwsSigV4Signer.sha256Hex(data, 0, length)
        val md5Base64 = Base64.encodeToString(md5Bytes, Base64.NO_WRAP)

        val headers = mapOf(
            "Content-Type" to "application/octet-stream",
            "Content-MD5" to md5Base64,
        )
        val signed = AwsSigV4Signer.signHeaders(
            method = "PUT",
            url = url,
            headers = headers,
            payloadSha256Hex = sha256Hex,
            accessKeyId = settings.accessKeyId,
            secretAccessKey = settings.secretAccessKey,
        )
        val body = data.toRequestBody("application/octet-stream".toMediaType(), 0, length)
        val reqBuilder = Request.Builder().url(url).put(body)
        signed.forEach { (k, v) -> reqBuilder.header(k, v) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            if (!resp.isSuccessful) {
                val errBody = resp.body?.string().orEmpty()
                if (resp.code == 404 && errBody.contains("NoSuchUpload", ignoreCase = true)) {
                    throw StaleMultipartUploadException("期限切れのマルチパートセッションを再初期化します: $errBody")
                }
                throw IOException("Part #$partNumber 送信失敗 (${resp.code}): $errBody")
            }
            val remoteEtag = resp.header("ETag")?.trim('"')
                ?: throw IOException("Part #$partNumber 応答に ETag がありません")
            return remoteEtag
        }
    }

    private fun completeMultipartUpload(
        settings: R2Settings,
        r2Key: String,
        uploadId: String,
        parts: List<CompletedPart>,
    ): String {
        val encodedUploadId = AwsSigV4Signer.awsUriEncode(uploadId)
        val url = buildObjectUrl(settings, r2Key, query = "uploadId=$encodedUploadId")
        val xml = buildString {
            append("<CompleteMultipartUpload>")
            for (p in parts) {
                append("<Part><PartNumber>${p.partNumber}</PartNumber><ETag>\"${p.etag}\"</ETag></Part>")
            }
            append("</CompleteMultipartUpload>")
        }
        val xmlBytes = xml.toByteArray(Charsets.UTF_8)
        val sha256Hex = AwsSigV4Signer.sha256Hex(xmlBytes)
        val headers = mapOf("Content-Type" to "application/xml")
        val signed = AwsSigV4Signer.signHeaders(
            method = "POST",
            url = url,
            headers = headers,
            payloadSha256Hex = sha256Hex,
            accessKeyId = settings.accessKeyId,
            secretAccessKey = settings.secretAccessKey,
        )
        val reqBuilder = Request.Builder()
            .url(url)
            .post(xmlBytes.toRequestBody("application/xml".toMediaType()))
        signed.forEach { (k, v) -> reqBuilder.header(k, v) }

        client.newCall(reqBuilder.build()).execute().use { resp ->
            val body = resp.body?.string().orEmpty()
            if (!resp.isSuccessful) {
                throw IOException("Multipart 完了失敗 (${resp.code}): $body")
            }
            val match = Regex("<ETag>(.*?)</ETag>").find(body)
            return match?.groupValues?.get(1)?.replace("&quot;", "")?.trim('"') ?: ""
        }
    }

    private fun readFully(input: InputStream, buffer: ByteArray): Int {
        var total = 0
        while (total < buffer.size) {
            val n = input.read(buffer, total, buffer.size - total)
            if (n < 0) break
            total += n
        }
        return total
    }

    private fun parseCompletedParts(json: String?): List<CompletedPart> {
        if (json.isNullOrBlank()) return emptyList()
        return runCatching {
            val arr = JSONArray(json)
            List(arr.length()) { i ->
                val obj = arr.getJSONObject(i)
                CompletedPart(
                    partNumber = obj.getInt("partNumber"),
                    etag = obj.getString("etag"),
                    md5Hex = obj.getString("md5Hex"),
                )
            }
        }.getOrDefault(emptyList())
    }

    private fun serializeCompletedParts(parts: List<CompletedPart>): String {
        val arr = JSONArray()
        for (p in parts) {
            arr.put(
                JSONObject()
                    .put("partNumber", p.partNumber)
                    .put("etag", p.etag)
                    .put("md5Hex", p.md5Hex),
            )
        }
        return arr.toString()
    }

    companion object {
        const val MULTIPART_CHUNK_SIZE = 16 * 1024 * 1024 // 16 MB
    }

    private class StaleMultipartUploadException(message: String) : IOException(message)
}
