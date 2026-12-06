package com.umeda.sd2r2.data

import androidx.room.Dao
import androidx.room.Insert
import androidx.room.OnConflictStrategy
import androidx.room.Query
import kotlinx.coroutines.flow.Flow

@Dao
interface UploadDao {
    @Query("SELECT * FROM upload_records WHERE fingerprint = :fingerprint LIMIT 1")
    suspend fun findByFingerprint(fingerprint: String): UploadRecordEntity?

    @Query("SELECT fingerprint FROM upload_records WHERE status = 'uploaded'")
    suspend fun getUploadedFingerprints(): List<String>

    @Query("SELECT * FROM upload_records ORDER BY updatedAt DESC LIMIT 200")
    fun observeRecentRecords(): Flow<List<UploadRecordEntity>>

    @Insert(onConflict = OnConflictStrategy.REPLACE)
    suspend fun upsert(record: UploadRecordEntity): Long

    @Query(
        """
        UPDATE upload_records
        SET status = :status, etag = :etag, multipartUploadId = NULL,
            completedPartsJson = NULL, errorMessage = :errorMessage, updatedAt = :updatedAt
        WHERE fingerprint = :fingerprint
        """
    )
    suspend fun markFinished(
        fingerprint: String,
        status: String,
        etag: String?,
        errorMessage: String?,
        updatedAt: Long = System.currentTimeMillis(),
    )

    @Query(
        """
        UPDATE upload_records
        SET status = 'failed', errorMessage = :errorMessage, updatedAt = :updatedAt
        WHERE fingerprint = :fingerprint
        """
    )
    suspend fun markFailed(
        fingerprint: String,
        errorMessage: String?,
        updatedAt: Long = System.currentTimeMillis(),
    )

    @Query(
        """
        UPDATE upload_records
        SET multipartUploadId = NULL, completedPartsJson = NULL, updatedAt = :updatedAt
        WHERE fingerprint = :fingerprint
        """
    )
    suspend fun clearMultipartCheckpoint(
        fingerprint: String,
        updatedAt: Long = System.currentTimeMillis(),
    )

    @Query(
        """
        UPDATE upload_records
        SET multipartUploadId = :uploadId, completedPartsJson = :partsJson,
            status = 'in_progress', updatedAt = :updatedAt
        WHERE fingerprint = :fingerprint
        """
    )
    suspend fun updateMultipartCheckpoint(
        fingerprint: String,
        uploadId: String,
        partsJson: String,
        updatedAt: Long = System.currentTimeMillis(),
    )
}
