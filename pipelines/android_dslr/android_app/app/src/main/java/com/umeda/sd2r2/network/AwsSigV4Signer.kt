package com.umeda.sd2r2.network

import java.net.URI
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import javax.crypto.Mac
import javax.crypto.spec.SecretKeySpec

/**
 * Lightweight, zero-SDK AWS Signature Version 4 signer tailored for Cloudflare R2 (S3 API).
 */
object AwsSigV4Signer {

    private const val ALGORITHM = "AWS4-HMAC-SHA256"
    const val R2_REGION = "auto"
    const val S3_SERVICE = "s3"

    fun signHeaders(
        method: String,
        url: String,
        headers: Map<String, String>,
        payloadSha256Hex: String,
        accessKeyId: String,
        secretAccessKey: String,
        region: String = R2_REGION,
        service: String = S3_SERVICE,
        now: Date = Date(),
    ): Map<String, String> {
        val uri = URI(url)
        val host = if (uri.port != -1) "${uri.host}:${uri.port}" else uri.host
        val amzDate = formatAmzDate(now)
        val dateStamp = amzDate.substring(0, 8)

        val canonicalHeadersMap = sortedMapOf<String, String>()
        for ((k, v) in headers) {
            canonicalHeadersMap[k.lowercase(Locale.US).trim()] = v.trim().replace(Regex("\\s+"), " ")
        }
        canonicalHeadersMap["host"] = host
        canonicalHeadersMap["x-amz-content-sha256"] = payloadSha256Hex
        canonicalHeadersMap["x-amz-date"] = amzDate

        val canonicalHeaders = canonicalHeadersMap.entries.joinToString("\n") { "${it.key}:${it.value}" } + "\n"
        val signedHeaders = canonicalHeadersMap.keys.joinToString(";")

        val canonicalUri = encodePath(uri.path.ifEmpty { "/" })
        val canonicalQuery = canonicalizeQuery(uri.rawQuery)

        val canonicalRequest = listOf(
            method.uppercase(Locale.US),
            canonicalUri,
            canonicalQuery,
            canonicalHeaders,
            signedHeaders,
            payloadSha256Hex,
        ).joinToString("\n")

        val credentialScope = "$dateStamp/$region/$service/aws4_request"
        val stringToSign = listOf(
            ALGORITHM,
            amzDate,
            credentialScope,
            sha256Hex(canonicalRequest.toByteArray(Charsets.UTF_8)),
        ).joinToString("\n")

        val signingKey = deriveSigningKey(secretAccessKey, dateStamp, region, service)
        val signature = hmacSha256(signingKey, stringToSign.toByteArray(Charsets.UTF_8)).toHex()

        val authorization = "$ALGORITHM Credential=$accessKeyId/$credentialScope, SignedHeaders=$signedHeaders, Signature=$signature"

        val finalHeaders = LinkedHashMap<String, String>()
        finalHeaders.putAll(headers)
        finalHeaders["Host"] = host
        finalHeaders["x-amz-date"] = amzDate
        finalHeaders["x-amz-content-sha256"] = payloadSha256Hex
        finalHeaders["Authorization"] = authorization
        return finalHeaders
    }

    fun sha256Hex(data: ByteArray, offset: Int = 0, length: Int = data.size): String {
        val md = MessageDigest.getInstance("SHA-256")
        md.update(data, offset, length)
        return md.digest().toHex()
    }

    fun md5Bytes(data: ByteArray, offset: Int = 0, length: Int = data.size): ByteArray {
        val md = MessageDigest.getInstance("MD5")
        md.update(data, offset, length)
        return md.digest()
    }

    fun computeMultipartEtag(partMd5BytesList: List<ByteArray>): String {
        val md = MessageDigest.getInstance("MD5")
        for (partMd5 in partMd5BytesList) {
            md.update(partMd5)
        }
        return "${md.digest().toHex()}-${partMd5BytesList.size}"
    }

    fun hexToBytes(hex: String): ByteArray {
        val clean = hex.trim()
        require(clean.length % 2 == 0) { "Invalid hex length" }
        return ByteArray(clean.length / 2) { i ->
            clean.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    fun ByteArray.toHex(): String = joinToString("") { "%02x".format(it) }

    fun encodePath(rawPath: String): String {
        return rawPath.split("/").joinToString("/") { segment ->
            awsUriEncode(segment)
        }
    }

    fun canonicalizeQuery(rawQuery: String?): String {
        if (rawQuery.isNullOrEmpty()) return ""
        return rawQuery.split("&")
            .filter { it.isNotEmpty() }
            .map { pair ->
                val idx = pair.indexOf('=')
                if (idx >= 0) {
                    val k = java.net.URLDecoder.decode(pair.substring(0, idx).replace("+", "%2B"), "UTF-8")
                    val v = java.net.URLDecoder.decode(pair.substring(idx + 1).replace("+", "%2B"), "UTF-8")
                    awsUriEncode(k) to awsUriEncode(v)
                } else {
                    val k = java.net.URLDecoder.decode(pair.replace("+", "%2B"), "UTF-8")
                    awsUriEncode(k) to ""
                }
            }
            .sortedWith(compareBy({ it.first }, { it.second }))
            .joinToString("&") { "${it.first}=${it.second}" }
    }

    fun awsUriEncode(input: String): String {
        val bytes = input.toByteArray(Charsets.UTF_8)
        val sb = StringBuilder(bytes.size)
        for (b in bytes) {
            val c = b.toInt() and 0xFF
            val isUnreserved = (c in 'A'.code..'Z'.code) ||
                (c in 'a'.code..'z'.code) ||
                (c in '0'.code..'9'.code) ||
                c == '-'.code || c == '_'.code || c == '.'.code || c == '~'.code
            if (isUnreserved) {
                sb.append(c.toChar())
            } else {
                sb.append("%%%02X".format(c))
            }
        }
        return sb.toString()
    }

    private fun formatAmzDate(date: Date): String {
        val sdf = SimpleDateFormat("yyyyMMdd'T'HHmmss'Z'", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("UTC")
        }
        return sdf.format(date)
    }

    private fun deriveSigningKey(
        secretKey: String,
        dateStamp: String,
        region: String,
        service: String,
    ): ByteArray {
        val kSecret = "AWS4$secretKey".toByteArray(Charsets.UTF_8)
        val kDate = hmacSha256(kSecret, dateStamp.toByteArray(Charsets.UTF_8))
        val kRegion = hmacSha256(kDate, region.toByteArray(Charsets.UTF_8))
        val kService = hmacSha256(kRegion, service.toByteArray(Charsets.UTF_8))
        return hmacSha256(kService, "aws4_request".toByteArray(Charsets.UTF_8))
    }

    private fun hmacSha256(key: ByteArray, data: ByteArray): ByteArray {
        val mac = Mac.getInstance("HmacSHA256")
        mac.init(SecretKeySpec(key, "HmacSHA256"))
        return mac.doFinal(data)
    }
}
