package com.ruet.mealtoken.data

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.nio.charset.StandardCharsets
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

interface CredentialProvider {
    fun getPassword(username: String): String?
    fun savePassword(username: String, password: String)
    fun hasPassword(username: String): Boolean
    fun deletePassword(username: String)
}

/**
 * Hardware-backed Android Keystore AES-256-GCM storage for portal password and session cookies.
 * Does not require screen unlock so scheduled background alarms can authenticate reliably.
 */
class SecureCredentialStore(context: Context) : CredentialProvider {
    private val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun getOrCreateKey(): SecretKey {
        val ks = KeyStore.getInstance(KEYSTORE_PROVIDER).apply { load(null) }
        val existing = ks.getKey(KEY_ALIAS, null)
        if (existing is SecretKey) return existing

        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, KEYSTORE_PROVIDER)
        val spec = KeyGenParameterSpec.Builder(
            KEY_ALIAS,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setRandomizedEncryptionRequired(true)
            .build()
        generator.init(spec)
        return generator.generateKey()
    }

    fun encryptString(plaintext: String): String {
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, getOrCreateKey())
        val iv = cipher.iv
        val ciphertext = cipher.doFinal(plaintext.toByteArray(StandardCharsets.UTF_8))
        val combined = ByteArray(iv.size + ciphertext.size)
        System.arraycopy(iv, 0, combined, 0, iv.size)
        System.arraycopy(ciphertext, 0, combined, iv.size, ciphertext.size)
        return Base64.encodeToString(combined, Base64.NO_WRAP)
    }

    fun decryptString(encoded: String): String? {
        return try {
            val combined = Base64.decode(encoded, Base64.NO_WRAP)
            if (combined.size <= GCM_IV_LENGTH) return null
            val iv = combined.copyOfRange(0, GCM_IV_LENGTH)
            val ciphertext = combined.copyOfRange(GCM_IV_LENGTH, combined.size)
            val cipher = Cipher.getInstance(TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateKey(), GCMParameterSpec(GCM_TAG_BITS, iv))
            String(cipher.doFinal(ciphertext), StandardCharsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    private fun keyForUser(username: String): String = "pw_${username.trim().lowercase()}"

    override fun savePassword(username: String, password: String) {
        val clean = username.trim()
        require(clean.isNotEmpty()) { "Username cannot be empty." }
        require(password.isNotEmpty()) { "Password cannot be empty." }
        prefs.edit().putString(keyForUser(clean), encryptString(password)).apply()
    }

    override fun getPassword(username: String): String? {
        val clean = username.trim()
        if (clean.isEmpty()) return null
        val blob = prefs.getString(keyForUser(clean), null) ?: return null
        return decryptString(blob)
    }

    override fun hasPassword(username: String): Boolean = !getPassword(username).isNullOrEmpty()

    override fun deletePassword(username: String) {
        val clean = username.trim()
        if (clean.isEmpty()) return
        prefs.edit().remove(keyForUser(clean)).apply()
    }

    fun saveEncryptedValue(key: String, value: String) {
        prefs.edit().putString(key, encryptString(value)).apply()
    }

    fun getEncryptedValue(key: String): String? {
        val blob = prefs.getString(key, null) ?: return null
        return decryptString(blob)
    }

    fun removeKey(key: String) {
        prefs.edit().remove(key).apply()
    }

    companion object {
        private const val PREFS_NAME = "ruet_meal_secure"
        private const val KEYSTORE_PROVIDER = "AndroidKeyStore"
        private const val KEY_ALIAS = "ruet_meal_token_aes_key"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
        private const val GCM_IV_LENGTH = 12
        private const val GCM_TAG_BITS = 128
    }
}
