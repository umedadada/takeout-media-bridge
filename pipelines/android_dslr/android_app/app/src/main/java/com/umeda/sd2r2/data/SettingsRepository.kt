package com.umeda.sd2r2.data

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import org.json.JSONObject

data class R2Settings(
    val accountId: String = "",
    val bucket: String = "dslr-staging",
    val accessKeyId: String = "",
    val secretAccessKey: String = "",
    val wifiOnly: Boolean = true,
    val chargingOnly: Boolean = false,
    val savedTreeUri: String = "",
    val extraFolders: String = "DCIM,PRIVATE/M4ROOT/CLIP",
) {
    val endpointUrl: String
        get() = if (accountId.isNotBlank()) {
            "https://${accountId.trim()}.r2.cloudflarestorage.com"
        } else {
            ""
        }

    val isConfigured: Boolean
        get() = accountId.isNotBlank() &&
            bucket.isNotBlank() &&
            accessKeyId.isNotBlank() &&
            secretAccessKey.isNotBlank()

    fun parsedTargetFolders(): List<String> =
        extraFolders.split(",")
            .map { it.trim().trim('/') }
            .filter { it.isNotEmpty() }
}

class SettingsRepository(context: Context) {

    private val prefs: SharedPreferences = try {
        val masterKey = MasterKey.Builder(context)
            .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
            .build()
        EncryptedSharedPreferences.create(
            context,
            "sd2r2_secure_prefs",
            masterKey,
            EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
            EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM,
        )
    } catch (_: Exception) {
        context.getSharedPreferences("sd2r2_fallback_prefs", Context.MODE_PRIVATE)
    }

    fun load(): R2Settings = R2Settings(
        accountId = prefs.getString(KEY_ACCOUNT_ID, "") ?: "",
        bucket = prefs.getString(KEY_BUCKET, "dslr-staging") ?: "dslr-staging",
        accessKeyId = prefs.getString(KEY_ACCESS_KEY_ID, "") ?: "",
        secretAccessKey = prefs.getString(KEY_SECRET_ACCESS_KEY, "") ?: "",
        wifiOnly = prefs.getBoolean(KEY_WIFI_ONLY, true),
        chargingOnly = prefs.getBoolean(KEY_CHARGING_ONLY, false),
        savedTreeUri = prefs.getString(KEY_SAVED_TREE_URI, "") ?: "",
        extraFolders = prefs.getString(KEY_EXTRA_FOLDERS, "DCIM,PRIVATE/M4ROOT/CLIP")
            ?: "DCIM,PRIVATE/M4ROOT/CLIP",
    )

    fun save(settings: R2Settings) {
        prefs.edit()
            .putString(KEY_ACCOUNT_ID, settings.accountId.trim())
            .putString(KEY_BUCKET, settings.bucket.trim())
            .putString(KEY_ACCESS_KEY_ID, settings.accessKeyId.trim())
            .putString(KEY_SECRET_ACCESS_KEY, settings.secretAccessKey.trim())
            .putBoolean(KEY_WIFI_ONLY, settings.wifiOnly)
            .putBoolean(KEY_CHARGING_ONLY, settings.chargingOnly)
            .putString(KEY_SAVED_TREE_URI, settings.savedTreeUri)
            .putString(KEY_EXTRA_FOLDERS, settings.extraFolders)
            .apply()
    }

    fun saveTreeUri(uriString: String) {
        prefs.edit().putString(KEY_SAVED_TREE_URI, uriString).apply()
    }

    /**
     * Import R2 settings from a JSON string such as:
     * {"account_id":"...","bucket":"dslr-staging","access_key_id":"...","secret_access_key":"..."}
     */
    fun importFromJson(jsonText: String): Result<R2Settings> = runCatching {
        val obj = JSONObject(jsonText.trim())
        val current = load()
        val updated = current.copy(
            accountId = obj.optString("account_id", current.accountId).ifBlank { current.accountId },
            bucket = obj.optString("bucket", current.bucket).ifBlank { current.bucket },
            accessKeyId = obj.optString("access_key_id", current.accessKeyId).ifBlank { current.accessKeyId },
            secretAccessKey = obj.optString("secret_access_key", current.secretAccessKey).ifBlank { current.secretAccessKey },
        )
        require(updated.isConfigured) { "JSON に必要なキー (account_id, access_key_id, secret_access_key) が不足しています" }
        save(updated)
        updated
    }

    companion object {
        private const val KEY_ACCOUNT_ID = "account_id"
        private const val KEY_BUCKET = "bucket"
        private const val KEY_ACCESS_KEY_ID = "access_key_id"
        private const val KEY_SECRET_ACCESS_KEY = "secret_access_key"
        private const val KEY_WIFI_ONLY = "wifi_only"
        private const val KEY_CHARGING_ONLY = "charging_only"
        private const val KEY_SAVED_TREE_URI = "saved_tree_uri"
        private const val KEY_EXTRA_FOLDERS = "extra_folders"
    }
}
