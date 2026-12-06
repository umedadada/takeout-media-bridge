package com.umeda.sd2r2.domain

import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone

enum class MediaType(val pathSegment: String) {
    IMAGE("image"),
    VIDEO("video"),
}

object MediaClassifier {

    val IMAGE_EXTENSIONS = setOf(
        "jpg", "jpeg", "png", "heic", "heif", "webp",
        "arw", "cr2", "cr3", "nef", "nrw", "raf", "orf",
        "rw2", "dng", "pef", "srw", "tif", "tiff",
    )

    val VIDEO_EXTENSIONS = setOf(
        "mp4", "mov", "m4v", "mts", "m2ts", "avi", "mkv",
    )

    val IGNORED_EXTENSIONS = setOf("thm", "xml", "xmp", "lrf")

    fun classify(filename: String): MediaType? {
        if (filename.isBlank() || filename.startsWith(".") || filename.startsWith("._")) {
            return null
        }
        val ext = filename.substringAfterLast('.', "").lowercase(Locale.ROOT)
        if (ext.isEmpty() || ext in IGNORED_EXTENSIONS) return null
        return when (ext) {
            in IMAGE_EXTENSIONS -> MediaType.IMAGE
            in VIDEO_EXTENSIONS -> MediaType.VIDEO
            else -> null
        }
    }

    fun fingerprint(relativePath: String, sizeBytes: Long, lastModified: Long): String =
        "$relativePath|$sizeBytes|$lastModified"

    fun buildR2Key(
        filename: String,
        mediaType: MediaType,
        lastModifiedMillis: Long,
        timeZone: TimeZone = TimeZone.getDefault(),
    ): String {
        val dateFolder = formatDateFolder(lastModifiedMillis, timeZone)
        val safeName = filename.replace("/", "_")
        return "android-dslr/inbox/$dateFolder/${mediaType.pathSegment}/$safeName"
    }

    fun formatDateFolder(epochMillis: Long, timeZone: TimeZone = TimeZone.getDefault()): String {
        val sdf = SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            this.timeZone = timeZone
        }
        return sdf.format(Date(if (epochMillis > 0) epochMillis else System.currentTimeMillis()))
    }

    fun formatIsoUtc(epochMillis: Long): String {
        val sdf = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }
        return sdf.format(Date(if (epochMillis > 0) epochMillis else System.currentTimeMillis()))
    }
}
