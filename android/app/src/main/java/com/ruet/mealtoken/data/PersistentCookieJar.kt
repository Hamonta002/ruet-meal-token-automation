package com.ruet.mealtoken.data

import okhttp3.Cookie
import okhttp3.CookieJar
import okhttp3.HttpUrl
import org.json.JSONArray
import org.json.JSONObject

/**
 * OkHttp CookieJar persisting session cookies encrypted inside Android Keystore storage.
 */
class PersistentCookieJar(
    private val secureStore: SecureCredentialStore,
) : CookieJar {

    private val lock = Any()
    private var cache: MutableMap<String, MutableList<Cookie>>? = null

    private fun ensureLoaded(): MutableMap<String, MutableList<Cookie>> {
        cache?.let { return it }
        val loaded = mutableMapOf<String, MutableList<Cookie>>()
        val raw = secureStore.getEncryptedValue(COOKIE_KEY)
        if (!raw.isNullOrBlank()) {
            try {
                val now = System.currentTimeMillis()
                val arr = JSONArray(raw)
                for (i in 0 until arr.length()) {
                    val obj = arr.getJSONObject(i)
                    val host = obj.getString("host")
                    val expiresAt = obj.getLong("expiresAt")
                    if (expiresAt < now) continue
                    val builder = Cookie.Builder()
                        .name(obj.getString("name"))
                        .value(obj.getString("value"))
                        .domain(obj.getString("domain"))
                        .path(obj.optString("path", "/"))
                        .expiresAt(expiresAt)
                    if (obj.optBoolean("secure", false)) builder.secure()
                    if (obj.optBoolean("httpOnly", false)) builder.httpOnly()
                    if (obj.optBoolean("hostOnly", false)) builder.hostOnlyDomain(obj.getString("domain"))
                    loaded.getOrPut(host) { mutableListOf() }.add(builder.build())
                }
            } catch (_: Exception) {
                loaded.clear()
            }
        }
        cache = loaded
        return loaded
    }

    private fun persist(store: Map<String, List<Cookie>>) {
        val now = System.currentTimeMillis()
        val arr = JSONArray()
        for ((host, cookies) in store) {
            for (c in cookies) {
                if (c.expiresAt < now) continue
                arr.put(
                    JSONObject().apply {
                        put("host", host)
                        put("name", c.name)
                        put("value", c.value)
                        put("domain", c.domain)
                        put("path", c.path)
                        put("expiresAt", c.expiresAt)
                        put("secure", c.secure)
                        put("httpOnly", c.httpOnly)
                        put("hostOnly", c.hostOnly)
                    }
                )
            }
        }
        secureStore.saveEncryptedValue(COOKIE_KEY, arr.toString())
    }

    override fun saveFromResponse(url: HttpUrl, cookies: List<Cookie>) {
        synchronized(lock) {
            val store = ensureLoaded()
            val list = store.getOrPut(url.host) { mutableListOf() }
            for (incoming in cookies) {
                list.removeAll { it.name == incoming.name && it.domain == incoming.domain && it.path == incoming.path }
                if (incoming.expiresAt >= System.currentTimeMillis()) {
                    list.add(incoming)
                }
            }
            persist(store)
        }
    }

    override fun loadForRequest(url: HttpUrl): List<Cookie> {
        synchronized(lock) {
            val store = ensureLoaded()
            val now = System.currentTimeMillis()
            val valid = mutableListOf<Cookie>()
            val list = store[url.host] ?: return emptyList()
            val it = list.iterator()
            var pruned = false
            while (it.hasNext()) {
                val c = it.next()
                if (c.expiresAt < now) {
                    it.remove()
                    pruned = true
                } else if (c.matches(url)) {
                    valid.add(c)
                }
            }
            if (pruned) persist(store)
            return valid
        }
    }

    fun clear() {
        synchronized(lock) {
            cache = mutableMapOf()
            secureStore.removeKey(COOKIE_KEY)
        }
    }

    companion object {
        private const val COOKIE_KEY = "ruet_portal_cookies_v1"
    }
}
