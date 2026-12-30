package com.ruet.mealtoken

import com.ruet.mealtoken.bg.ScheduledAlarmReceiver
import com.ruet.mealtoken.bg.computeNextAlarm
import com.ruet.mealtoken.data.AppEventRecord
import com.ruet.mealtoken.data.AppSettings
import com.ruet.mealtoken.data.CredentialProvider
import com.ruet.mealtoken.data.DuplicatePurchaseException
import com.ruet.mealtoken.data.ExecutionRecord
import com.ruet.mealtoken.data.MealTokenStore
import com.ruet.mealtoken.data.NotificationRecord
import com.ruet.mealtoken.data.PortalTxRow
import com.ruet.mealtoken.data.PurchaseRecord
import com.ruet.mealtoken.data.computeReminderLeadMinutes
import com.ruet.mealtoken.data.portalTxFingerprint
import com.ruet.mealtoken.portal.PortalNotifier
import com.ruet.mealtoken.portal.PortalParser
import com.ruet.mealtoken.portal.RuetPortalClient
import okhttp3.Cookie
import okhttp3.CookieJar
import okhttp3.HttpUrl
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalDate
import java.time.LocalDateTime
import java.util.concurrent.atomic.AtomicInteger

private class MemoryCookieJar : CookieJar {
    private val cookies = mutableListOf<Cookie>()
    override fun saveFromResponse(url: HttpUrl, cookies: List<Cookie>) {
        for (c in cookies) {
            this.cookies.removeAll { it.name == c.name }
            this.cookies.add(c)
        }
    }
    override fun loadForRequest(url: HttpUrl): List<Cookie> = cookies.filter { it.matches(url) }
}

private class FakeCredentials(private val pw: String = "secret") : CredentialProvider {
    override fun getPassword(username: String): String? = if (username.isNotBlank()) pw else null
    override fun savePassword(username: String, password: String) {}
    override fun hasPassword(username: String): Boolean = username.isNotBlank()
    override fun deletePassword(username: String) {}
}

private class RecordingNotifier : PortalNotifier {
    val events = mutableListOf<Pair<String, String>>()
    override fun notify(
        eventType: String,
        title: String?,
        message: String,
        dedupeKey: String?,
        mealDate: String?,
        scheduledFor: String?,
    ): Boolean {
        events.add(eventType to message)
        return true
    }
}

private class InMemoryStore : MealTokenStore {
    private var nextId = 1L
    val purchases = mutableListOf<PurchaseRecord>()
    val executions = mutableListOf<ExecutionRecord>()
    val txs = mutableMapOf<String, PortalTxRow>()
    val cancelled = mutableSetOf<String>()
    val dedupeKeys = mutableSetOf<String>()

    override fun startExecution(triggerSource: String, mode: String, mealDate: String?, mealType: String?): Long {
        val id = nextId++
        executions.add(ExecutionRecord(id, "now", null, triggerSource, mode, mealDate, mealType, "running", null, null, null, 1, ""))
        return id
    }

    override fun finishExecution(executionId: Long, status: String, message: String, price: Double?, balanceBefore: Double?, balanceAfter: Double?, attempts: Int, mealDate: String?) {
        val idx = executions.indexOfFirst { it.id == executionId }
        if (idx >= 0) {
            executions[idx] = executions[idx].copy(status = status, message = message, price = price, balanceBefore = balanceBefore, balanceAfter = balanceAfter, attempts = attempts)
        }
    }

    override fun hasActivePurchase(mealDate: String): Boolean =
        purchases.any { it.mealDate == mealDate && it.status in setOf("reserved", "completed") }

    override fun reservePurchase(mealDate: String, mealType: String, price: Double?, source: String, executionId: Long?, note: String?): Long {
        if (hasActivePurchase(mealDate)) throw DuplicatePurchaseException("Duplicate for $mealDate")
        val id = nextId++
        purchases.add(PurchaseRecord(id, mealDate, mealType, price, "reserved", source, null, null, note, "now"))
        return id
    }

    override fun recordAwaitingConfirmation(mealDate: String, mealType: String, price: Double?, executionId: Long?, note: String?): Long {
        val id = nextId++
        purchases.add(PurchaseRecord(id, mealDate, mealType, price, "awaiting_confirmation", "android_semi_auto", null, null, note, "now"))
        return id
    }

    override fun markPurchaseCompleted(purchaseId: Long, portalReference: String?, balanceAfter: Double?, note: String?, price: Double?) {
        val idx = purchases.indexOfFirst { it.id == purchaseId }
        if (idx >= 0) {
            purchases[idx] = purchases[idx].copy(status = "completed", portalReference = portalReference, balanceAfter = balanceAfter, note = note, price = price)
        }
    }

    override fun markPurchaseFailed(purchaseId: Long, status: String, note: String?) {
        val idx = purchases.indexOfFirst { it.id == purchaseId }
        if (idx >= 0) purchases[idx] = purchases[idx].copy(status = status, note = note)
    }

    override fun recordExternalPurchase(mealDate: String, mealType: String, price: Double?, portalReference: String?, balanceAfter: Double?, note: String?): Long? {
        if (hasActivePurchase(mealDate)) return purchases.first { it.mealDate == mealDate }.id
        val id = nextId++
        purchases.add(PurchaseRecord(id, mealDate, mealType, price, "completed", "portal_sync", portalReference, balanceAfter, note, "now"))
        return id
    }

    override fun upsertPortalTransactions(transactions: List<PortalTxRow>): Int {
        var added = 0
        for (tx in transactions) {
            val fp = portalTxFingerprint(tx)
            if (txs.putIfAbsent(fp, tx) == null) added++
        }
        return added
    }

    override fun hasPortalMealDeduction(mealDate: String): Boolean =
        txs.values.any { it.extractedMealDate == mealDate && it.txType.lowercase().contains("deduction") && it.status.lowercase() == "completed" }

    override fun tryClaimNotification(eventType: String, title: String, message: String, dedupeKey: String?, mealDate: String?, scheduledFor: String?): Long? {
        if (dedupeKey != null && !dedupeKeys.add(dedupeKey)) return null
        return nextId++
    }

    override fun updateNotificationDelivered(notificationId: Long, delivered: Boolean) {}
    override fun cancelUpcomingPurchase(mealDate: String, reason: String) { cancelled.add(mealDate) }
    override fun clearUpcomingCancellation(mealDate: String) { cancelled.remove(mealDate) }
    override fun isPurchaseCancelled(mealDate: String): Boolean = mealDate in cancelled
    override fun logEvent(level: String, module: String, eventType: String, message: String) {}
    override fun getPurchaseHistory(limit: Int): List<PurchaseRecord> = purchases
    override fun getRecentExecutions(limit: Int): List<ExecutionRecord> = executions
    override fun getLastExecution(): ExecutionRecord? = executions.lastOrNull()
    override fun getNotificationHistory(limit: Int): List<NotificationRecord> = emptyList()
    override fun getEvents(limit: Int): List<AppEventRecord> = emptyList()
}

class PortalAndLogicTest {

    @Test
    fun settingsAndCustomReminderIntervalsAndAlarmPlanner() {
        val s = AppSettings(
            scheduleEnabled = true,
            scheduleTime = "21:30",
            reminderMinutesBefore = 50,
            secondReminder5Min = true,
        )
        assertNull(s.validate())
        assertEquals(listOf(50, 5), computeReminderLeadMinutes(s))

        val s5 = s.copy(reminderMinutesBefore = 5, secondReminder5Min = true)
        assertEquals(listOf(5), computeReminderLeadMinutes(s5))

        assertNotNull(AppSettings(reminderMinutesBefore = 0).validate())
        assertNotNull(AppSettings(reminderMinutesBefore = 1441).validate())
        assertNotNull(AppSettings(baseUrl = "http://students.ruet.ac.bd").validate())

        val alarm1 = computeNextAlarm(s, LocalDateTime.of(2026, 12, 28, 20, 0))
        assertNotNull(alarm1)
        assertEquals(ScheduledAlarmReceiver.ACTION_REMINDER, alarm1!!.action)
        assertEquals(LocalDateTime.of(2026, 12, 28, 20, 40), alarm1.triggerAt)
        assertEquals(50, alarm1.leadMinutes)

        val alarm2 = computeNextAlarm(s, LocalDateTime.of(2026, 12, 28, 20, 41))
        assertEquals(LocalDateTime.of(2026, 12, 28, 21, 25), alarm2!!.triggerAt)
        assertEquals(5, alarm2.leadMinutes)

        val alarm3 = computeNextAlarm(s, LocalDateTime.of(2026, 12, 28, 21, 26))
        assertEquals(ScheduledAlarmReceiver.ACTION_EXECUTE, alarm3!!.action)
        assertEquals(LocalDateTime.of(2026, 12, 28, 21, 30), alarm3.triggerAt)

        // When tomorrow's meal (2026-12-29) is already purchased, next alarm skips straight to Dec 29!
        val alarmSkipped = computeNextAlarm(s, LocalDateTime.of(2026, 12, 28, 20, 0)) { mealDate ->
            mealDate == "2026-12-29"
        }
        assertNotNull(alarmSkipped)
        assertEquals("2026-12-30", alarmSkipped!!.mealDate)
        assertEquals(LocalDateTime.of(2026, 12, 29, 20, 40), alarmSkipped.triggerAt)
        assertEquals("Reminder • 50m before", alarmSkipped.friendlyLabel())
    }

    @Test
    fun parsersScopeToRegularFormAndDetectChallenges() {
        val html = """
            <html><body>
              <div class="card"><div class="card-body">
                <h5>Guest Coupon</h5>
                <form method="POST" action="/student/dining/guest-coupon">
                  <input type="hidden" name="_token" value="guest-tok">
                  <label for="meal_type">Meal Type</label>
                  <select id="guest_meal_type" name="meal_type"><option value="lunch">Lunch</option></select>
                </form>
              </div></div>
              <div class="card"><div class="card-body">
                <h5>Dining Wallet</h5><h2 class="mb-2">Tk 760.00</h2>
                <p class="text-muted mb-3">Current meal rate: Tk 40.00 each</p>
              </div></div>
              <div class="card"><div class="card-body">
                <h5 class="card-title">Purchase Next-Day Meal</h5>
                <form method="POST" action="/student/dining/token">
                  <input type="hidden" name="_token" value="reg-tok">
                  <input type="text" value="29 Dec 2026" disabled>
                  <select id="meal_type" name="meal_type">
                    <option value="lunch">Lunch - Tk 40.00</option>
                    <option value="both">Lunch &amp; Dinner - Tk 80.00</option>
                  </select>
                  <button type="submit">Buy</button>
                </form>
              </div></div>
            </body></html>
        """.trimIndent()
        val snap = PortalParser.parseDiningPage(PortalParser.parseHtml(html, "https://students.ruet.ac.bd/student/dining"))
        assertEquals(760.0, snap.walletBalance!!, 0.001)
        assertEquals(40.0, snap.mealRate!!, 0.001)
        assertEquals(LocalDate.of(2026, 12, 29), snap.portalMealDate)
        assertEquals("reg-tok", snap.csrfToken)
        assertTrue(snap.formActionUrl!!.endsWith("/student/dining/token"))
        assertEquals(80.0, snap.findOption("both")!!.price!!, 0.001)

        val capDoc = PortalParser.parseHtml("""<html><body><div class="g-recaptcha" data-sitekey="x"></div></body></html>""", "https://example.com")
        assertNotNull(PortalParser.detectSecurityChallenge(capDoc))
    }

    @Test
    fun mockPortalLoginDryRunAutoVerifyAndDuplicatePrevention() {
        val server = MockWebServer()
        val targetDate = LocalDate.of(2026, 12, 29)
        var balance = 200.0
        var bought = false
        val tokenPosts = AtomicInteger(0)
        val guestPosts = AtomicInteger(0)
        var captchaOnLogin = false

        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.path ?: "/"
                val authed = request.getHeader("Cookie")?.contains("sid=ok") == true
                return when {
                    path == "/login" && request.method == "GET" -> {
                        val cap = if (captchaOnLogin) """<div class="g-recaptcha" data-sitekey="mock"></div>""" else ""
                        MockResponse().setBody(
                            """<html><body>$cap<form method="POST" action="/login">
                               <input type="hidden" name="_token" value="csrf-login">
                               <input type="email" id="email" name="email">
                               <input type="password" id="password" name="password">
                               <input type="checkbox" id="remember_me" name="remember">
                               <button type="submit">Sign In to Portal</button></form></body></html>"""
                        )
                    }

                    path == "/login" && request.method == "POST" -> MockResponse()
                        .setResponseCode(302)
                        .addHeader("Set-Cookie", "sid=ok; Path=/")
                        .addHeader("Location", "/dashboard")

                    !authed -> MockResponse().setResponseCode(302).addHeader("Location", "/login")

                    path == "/dashboard" -> {
                        val st = if (bought) "Lunch & Dinner Purchased" else "Not Purchased"
                        MockResponse().setBody(
                            """<html><body><aside id="layout-menu"></aside>
                               <div class="card"><div class="card-body"><div class="row text-center">
                               <div class="col-md-4"><p class="text-muted">Dining Wallet</p><p class="fw-bold">৳${"%.2f".format(balance)}</p></div>
                               <div class="col-md-4"><p class="text-muted">Tomorrow's Meal</p><p class="fw-bold">$st</p></div>
                               </div></div></div></body></html>"""
                        )
                    }

                    path == "/student/dining" -> {
                        val row = if (bought) "<tr><td>29 Dec 2026</td><td>Lunch &amp; Dinner</td><td>1</td><td>2</td><td>Tk 80.00</td></tr>" else ""
                        MockResponse().setBody(
                            """<html><body><aside id="layout-menu"></aside>
                               <div class="card"><h5>Guest Coupon</h5>
                                 <form method="POST" action="/student/dining/guest-coupon">
                                   <input type="hidden" name="_token" value="g">
                                   <select id="guest_meal_type" name="meal_type"><option value="lunch">Lunch</option></select>
                                   <button type="submit">Buy Guest Coupon</button>
                                 </form></div>
                               <div class="card"><h5>Dining Wallet</h5><h2 class="mb-2">Tk ${"%.2f".format(balance)}</h2>
                                 <p class="text-muted">Current meal rate: Tk 40.00 each</p></div>
                               <div class="card"><h5 class="card-title">Purchase Next-Day Meal</h5>
                                 <form method="POST" action="/student/dining/token">
                                   <input type="hidden" name="_token" value="reg">
                                   <input type="text" value="29 Dec 2026" disabled>
                                   <select id="meal_type" name="meal_type">
                                     <option value="lunch">Lunch - Tk 40.00</option>
                                     <option value="both">Lunch &amp; Dinner - Tk 80.00</option>
                                   </select>
                                   <button type="submit">Buy</button>
                                 </form></div>
                               <div class="card"><table><thead><tr><th>DATE</th><th>MEAL TYPE</th><th>TOKENS</th><th>MEALS</th><th>TOTAL</th></tr></thead>
                                 <tbody>$row</tbody></table></div></body></html>"""
                        )
                    }

                    path == "/student/dining/guest-coupon" && request.method == "POST" -> {
                        guestPosts.incrementAndGet()
                        MockResponse().setResponseCode(200)
                    }

                    path == "/student/dining/token" && request.method == "POST" -> {
                        tokenPosts.incrementAndGet()
                        bought = true
                        balance -= 80.0
                        MockResponse().setResponseCode(302).addHeader("Location", "/student/dining")
                    }

                    path == "/student/dining/transactions" -> {
                        val row = if (bought) {
                            "<tr><td>28 Dec 2026</td><td>Deduction</td><td>Wallet</td><td>Tk 80.00</td><td>Completed</td><td>Tk ${"%.2f".format(balance)}</td><td>Meal token purchase for 2026-12-29</td></tr>"
                        } else ""
                        MockResponse().setBody(
                            """<html><body><aside id="layout-menu"></aside>
                               <table><thead><tr><th>DATE</th><th>TYPE</th><th>METHOD</th><th>AMOUNT</th><th>STATUS</th><th>BALANCE</th><th>NOTE</th></tr></thead>
                               <tbody>$row</tbody></table></body></html>"""
                        )
                    }

                    else -> MockResponse().setResponseCode(404)
                }
            }
        }
        server.start()
        try {
            val baseUrl = server.url("").toString().trimEnd('/')
            val store = InMemoryStore()
            val notifier = RecordingNotifier()
            val client = RuetPortalClient(MemoryCookieJar(), store, FakeCredentials(), notifier)
            val settings = AppSettings(
                baseUrl = baseUrl,
                username = "student@ruet.ac.bd",
                mealType = "both",
                purchaseMode = "semi_auto",
                autoModeConfirmed = false,
                retryDelaySeconds = 1,
                maxRetries = 1,
            )

            // 1. Dry-run never posts.
            val dryRes = client.runPurchaseFlow(settings, modeOverride = "dry_run", targetDateOverride = targetDate)
            assertEquals("dry_run_ok", dryRes.status)
            assertEquals(0, tokenPosts.get())
            assertEquals(0, guestPosts.get())

            // 2. Unconfirmed auto mode is blocked.
            val blockedRes = client.runPurchaseFlow(settings.copy(purchaseMode = "auto"), targetDateOverride = targetDate)
            assertEquals("cancelled", blockedRes.status)
            assertEquals(0, tokenPosts.get())

            // 3. One-tap Buy Now (singleRunConfirmAuto = true) executes and verifies.
            val buyRes = client.runPurchaseFlow(
                settings,
                modeOverride = "auto",
                triggerSource = "notification_buy_now",
                targetDateOverride = targetDate,
                singleRunConfirmAuto = true,
            )
            assertEquals("success", buyRes.status)
            assertEquals(120.0, buyRes.balanceAfter!!, 0.001)
            assertEquals(1, tokenPosts.get())
            assertEquals(0, guestPosts.get())

            // 4. Duplicate run is blocked immediately.
            val dupRes = client.runPurchaseFlow(settings, modeOverride = "auto", targetDateOverride = targetDate, singleRunConfirmAuto = true)
            assertEquals("skipped_duplicate", dupRes.status)
            assertEquals(1, tokenPosts.get())

            // 5. CAPTCHA on fresh session is refused cleanly.
            captchaOnLogin = true
            val capClient = RuetPortalClient(MemoryCookieJar(), InMemoryStore(), FakeCredentials(), RecordingNotifier())
            val capRes = capClient.runPurchaseFlow(settings, modeOverride = "dry_run", targetDateOverride = targetDate)
            assertEquals("login_failed", capRes.status)
            assertTrue(capRes.message.contains("reCAPTCHA"))
        } finally {
            server.shutdown()
        }
    }
}
