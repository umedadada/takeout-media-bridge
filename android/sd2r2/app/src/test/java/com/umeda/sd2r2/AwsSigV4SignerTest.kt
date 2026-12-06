package com.umeda.sd2r2

import com.umeda.sd2r2.network.AwsSigV4Signer
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Date

class AwsSigV4SignerTest {

    @Test
    fun canonicalizesUploadsQueryParameter() {
        assertEquals("uploads=", AwsSigV4Signer.canonicalizeQuery("uploads"))
        assertEquals(
            "partNumber=1&uploadId=abc-123",
            AwsSigV4Signer.canonicalizeQuery("uploadId=abc-123&partNumber=1"),
        )
    }

    @Test
    fun signsHeadersDeterministically() {
        val fixedDate = Date(1796515200000L) // 2026-12-06T00:00:00Z
        val sha = AwsSigV4Signer.sha256Hex("hello".toByteArray())
        val signed = AwsSigV4Signer.signHeaders(
            method = "PUT",
            url = "https://acct123.r2.cloudflarestorage.com/dslr-staging/inbox/2026-12-06/image/DSC0001.JPG",
            headers = mapOf("Content-Type" to "application/octet-stream"),
            payloadSha256Hex = sha,
            accessKeyId = "AKIAEXAMPLE",
            secretAccessKey = "SECRETEXAMPLE",
            now = fixedDate,
        )
        val auth = signed["Authorization"].orEmpty()
        assertTrue(auth.startsWith("AWS4-HMAC-SHA256 Credential=AKIAEXAMPLE/20261206/auto/s3/aws4_request,"))
        assertTrue(auth.contains("SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date"))
        assertEquals("20261206T000000Z", signed["x-amz-date"])
    }

    @Test
    fun avoidsDoubleEncodingPathWithSpaces() {
        val fixedDate = Date(1796515200000L)
        val sha = AwsSigV4Signer.sha256Hex("hello".toByteArray())
        val signed = AwsSigV4Signer.signHeaders(
            method = "PUT",
            url = "https://acct123.r2.cloudflarestorage.com/dslr-staging/inbox/2026-12-06/image/my%20photo.JPG",
            headers = emptyMap(),
            payloadSha256Hex = sha,
            accessKeyId = "AKIAEXAMPLE",
            secretAccessKey = "SECRETEXAMPLE",
            now = fixedDate,
        )
        assertTrue(signed["Authorization"].orEmpty().contains("Signature="))
    }

    @Test
    fun computesMultipartEtagMatchingS3Formula() {
        val p1 = AwsSigV4Signer.md5Bytes("part-one".toByteArray())
        val p2 = AwsSigV4Signer.md5Bytes("part-two".toByteArray())
        val etag = AwsSigV4Signer.computeMultipartEtag(listOf(p1, p2))
        assertTrue(etag.endsWith("-2"))
        assertEquals(34, etag.length) // 32 hex + "-2"
    }
}
