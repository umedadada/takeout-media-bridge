package com.umeda.sd2r2.data

import androidx.room.Entity
import androidx.room.Index
import androidx.room.PrimaryKey

@Entity(
    tableName = "upload_records",
    indices = [
        Index(value = ["fingerprint"], unique = true),
        Index(value = ["status"]),
    ],
)
data class UploadRecordEntity(
    @PrimaryKey(autoGenerate = true) val id: Long = 0,
    val fingerprint: String,       // "$relativePath|$sizeBytes|$lastModified"
    val relativePath: String,
    val filename: String,
    val mediaType: String,         // "image" | "video"
    val sizeBytes: Long,
    val lastModified: Long,
    val r2Key: String,
    val etag: String? = null,
    val status: String,            // "in_progress" | "uploaded" | "failed"
    val multipartUploadId: String? = null,
    val completedPartsJson: String? = null, // JSON array of {partNumber, etag, md5Hex}
    val errorMessage: String? = null,
    val updatedAt: Long = System.currentTimeMillis(),
)
