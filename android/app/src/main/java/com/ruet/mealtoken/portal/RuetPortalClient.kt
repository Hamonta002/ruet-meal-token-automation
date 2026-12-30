package com.ruet.mealtoken.portal

import com.ruet.mealtoken.data.AppSettings
import com.ruet.mealtoken.data.CredentialProvider
import com.ruet.mealtoken.data.DuplicatePurchaseException
import com.ruet.mealtoken.data.MealTokenStore
import com.ruet.mealtoken.data.PortalDefaults
import com.ruet.mealtoken.data.PortalTxRow
import com.ruet.mealtoken.data.computeTargetMealDate
import com.ruet.mealtoken.data.shouldRunOnDate
import okhttp3.CookieJar
import okhttp3.FormBody
import okhttp3.OkHttpClient
import okhttp3.Request
import org.jsoup.nodes.Document
import java.io.IOException
import java.time.LocalDate
import java.util.concurrent.TimeUnit

private val COMPLETED_STATUSES = setOf("completed", "approved", "success", "paid")
private val PENDING_STATUSES = setOf("pending", "processing")
private val FAILED_STATUSES = setOf("failed", "rejected", "cancelled", "canceled")
private val FAILURE_TEXT_REGEX = Regex(
    "(insufficient|not enough|failed|error|unable|closed|expired|already|cutoff|limit|invalid)",
    RegexOption.IGNORE_CASE,
)

private data class PageResponse(
    val url: String,
    val statusCode: Int,
    val doc: Document,
)

/**
 * Lightweight native HTTP engine for https://students.ruet.ac.bd (no Chromium/laptop needed).
 * Mirrors every safety guard of the desktop Playwright automation:
 * - Never bypasses CAPTCHA/OTP/MFA
 * - Strictly posts to /student/dining/token (never Guest Coupon/Recharge/Transfer)
 * - Atomic SQLite reservation before POST
 * - Only retries transient pre-submit errors; keeps lock on ambiguous post-submit outcomes
 */
class RuetPortalClient(
    private val cookieJar: CookieJar,
    private val store: MealTokenStore,
    private val credentials: CredentialProvider,
    private val notifier: PortalNotifier? = null,
    private val httpClient: OkHttpClient = defaultClient(cookieJar),
    private val sleepFn: (Long) -> Unit = { ms -> Thread.sleep(ms) },
) {
    private fun getPage(url: String): PageResponse {
        val req = Request.Builder()
            .url(url)
            .header("User-Agent", "Mozilla/5.0 (Linux; Android 14) RUETMealToken/1.0")
            .header("Accept", "text/html,application/xhtml+xml")
            .get()
            .build()
        return executeRequest(req)
    }

    private fun postForm(url: String, formBody: FormBody, referer: String): PageResponse {
        val req = Request.Builder()
            .url(url)
            .header("User-Agent", "Mozilla/5.0 (Linux; Android 14) RUETMealToken/1.0")
            .header("Accept", "text/html,application/xhtml+xml")
            .header("Referer", referer)
            .post(formBody)
            .build()
        return executeRequest(req)
    }

    private fun executeRequest(req: Request): PageResponse {
        val response = try {
            httpClient.newCall(req).execute()
        } catch (exc: IOException) {
            throw NetworkConnectionException("Network error reaching ${req.url}: ${exc.message}", exc)
        }
        response.use { resp ->
            val finalUrl = resp.request.url.toString()
            val body = resp.body?.string().orEmpty()
            if (resp.code >= 500) {
                throw SiteUnavailableException("Portal returned HTTP ${resp.code} at $finalUrl.")
            }
            return PageResponse(
                url = finalUrl,
                statusCode = resp.code,
                doc = PortalParser.parseHtml(body, finalUrl),
            )
        }
    }

    private fun checkChallenge(doc: Document) {
        val challenge = PortalParser.detectSecurityChallenge(doc)
        if (challenge != null) {
            throw SecurityChallengeException(
                "$challenge detected on portal. Manual action required; automation will not bypass it."
            )
        }
    }

    private fun ensureAuthenticated(settings: AppSettings): PageResponse {
        val dashboardUrl = settings.portalUrl(PortalPaths.DASHBOARD)
        val initial = getPage(dashboardUrl)
        checkChallenge(initial.doc)
        if (PortalParser.isAuthenticatedPage(initial.url, initial.doc)) {
            return initial
        }
        if (!PortalParser.isLoginPage(initial.url, initial.doc)) {
            throw SiteUnavailableException("Unexpected portal page at ${initial.url}; login markers missing.")
        }

        val username = settings.username.trim()
        val password = credentials.getPassword(username)
        if (username.isEmpty() || password.isNullOrEmpty()) {
            throw SessionExpiredException("Session expired and no credentials saved in Android Keystore.")
        }

        val loginForm = PortalParser.parseLoginForm(initial.doc)
            ?: throw SiteUnavailableException("Login page layout changed: form not found.")
        val formBuilder = FormBody.Builder()
            .add("_token", loginForm.csrfToken)
            .add("email", username)
            .add("password", password)
        if (loginForm.hasRememberMe) {
            formBuilder.add("remember", "on")
        }

        val afterLogin = postForm(loginForm.actionUrl, formBuilder.build(), initial.url)
        checkChallenge(afterLogin.doc)

        if (PortalParser.isAuthenticatedPage(afterLogin.url, afterLogin.doc)) {
            return afterLogin
        }
        if (PortalParser.isLoginPage(afterLogin.url, afterLogin.doc)) {
            val detail = PortalParser.extractAlerts(afterLogin.doc).ifBlank {
                "Still on login page after submitting credentials."
            }
            throw LoginFailedException("Login failed: $detail")
        }
        throw SiteUnavailableException("Unexpected redirect after login to ${afterLogin.url}.")
    }

    fun syncPortalStatusReadOnly(settings: AppSettings) {
        ensureAuthenticated(settings)
        syncPortalHistory(settings)
    }

    fun syncPortalHistory(settings: AppSettings): List<PortalTxRow> {
        val resp = getPage(settings.portalUrl(PortalPaths.DINING_TRANSACTIONS))
        checkChallenge(resp.doc)
        if (PortalParser.isLoginPage(resp.url, resp.doc)) {
            throw SessionExpiredException("Session expired while loading transaction history.")
        }
        val txs = PortalParser.parseTransactions(resp.doc)
        if (txs.isNotEmpty()) {
            store.upsertPortalTransactions(txs)
            for (tx in txs) {
                val mealDateIso = tx.extractedMealDate ?: continue
                val txType = tx.txType.lowercase()
                val status = tx.status.lowercase()
                if (txType.contains("deduction") && status in COMPLETED_STATUSES) {
                    store.recordExternalPurchase(
                        mealDate = mealDateIso,
                        mealType = "unknown",
                        price = tx.amount,
                        portalReference = tx.note.ifBlank { null },
                        balanceAfter = tx.balanceAfter,
                        note = tx.note.ifBlank { null },
                    )
                }
            }
        }
        return txs
    }

    private fun verifyPurchase(settings: AppSettings, mealDate: LocalDate): VerificationResult {
        val evidence = mutableListOf<String>()
        val targetIso = mealDate.toString()
        var walletAfter: Double? = null
        var pending = false
        var portalRef: String? = null

        val txs = syncPortalHistory(settings)
        val matchedTx = txs.firstOrNull { tx ->
            tx.txType.lowercase().contains("deduction") &&
                (tx.extractedMealDate == targetIso || tx.note.contains(targetIso))
        }
        if (matchedTx != null) {
            val st = matchedTx.status.lowercase()
            walletAfter = matchedTx.balanceAfter
            portalRef = matchedTx.note.ifBlank { "Meal deduction $targetIso" }
            if (st in COMPLETED_STATUSES) {
                evidence.add("Transaction history shows '${matchedTx.status}' deduction ($portalRef).")
            } else if (st in PENDING_STATUSES) {
                pending = true
                evidence.add("Transaction history shows '${matchedTx.status}' deduction ($portalRef).")
            } else if (st in FAILED_STATUSES) {
                evidence.add("Transaction history shows '${matchedTx.status}' for $targetIso.")
            }
        }

        val diningPage = getPage(settings.portalUrl(PortalPaths.DINING))
        checkChallenge(diningPage.doc)
        val diningSnap = PortalParser.parseDiningPage(diningPage.doc)
        if (walletAfter == null) walletAfter = diningSnap.walletBalance
        val summaryRow = diningSnap.summaryHasDate(mealDate)
        if (summaryRow != null) {
            evidence.add("Daily Meal Summary lists ${summaryRow.mealType} for $targetIso.")
        }
        if (diningSnap.barcodePresent) {
            evidence.add("Token barcode card is visible on Dining Management page.")
        }

        val dashPage = getPage(settings.portalUrl(PortalPaths.DASHBOARD))
        val dashSnap = PortalParser.parseDashboard(dashPage.doc)
        if (walletAfter == null) walletAfter = dashSnap.walletBalance
        if (dashSnap.indicatesAlreadyPurchased) {
            evidence.add("Dashboard shows Tomorrow's Meal as '${dashSnap.tomorrowsMealStatus}'.")
        }

        val txConfirmed = matchedTx != null && matchedTx.status.lowercase() in COMPLETED_STATUSES
        val txFailed = matchedTx != null && matchedTx.status.lowercase() in FAILED_STATUSES
        val verified = (txConfirmed || summaryRow != null) && !(txFailed && summaryRow == null)

        return VerificationResult(
            verified = verified,
            pending = pending && !verified,
            evidence = evidence,
            walletBalanceAfter = walletAfter,
            portalReference = portalRef,
            matchedTx = matchedTx,
            summaryRow = summaryRow,
            barcodePresent = diningSnap.barcodePresent,
        )
    }

    fun runPurchaseFlow(
        settings: AppSettings,
        modeOverride: String? = null,
        mealTypeOverride: String? = null,
        triggerSource: String = "manual",
        targetDateOverride: LocalDate? = null,
        singleRunConfirmAuto: Boolean = false,
        enforceExactDate: Boolean = true,
    ): ExecutionResult {
        val effectiveSettings = if (mealTypeOverride != null) {
            settings.copy(mealType = mealTypeOverride)
        } else {
            settings
        }
        val mode = modeOverride ?: effectiveSettings.purchaseMode
        val autoConfirmed = effectiveSettings.autoModeConfirmed || singleRunConfirmAuto
        val targetDate = targetDateOverride ?: computeTargetMealDate()
        val mealDateIso = targetDate.toString()
        val mealLabel = PortalDefaults.MEAL_LABELS[effectiveSettings.mealType] ?: effectiveSettings.mealType

        val execId = store.startExecution(triggerSource, mode, mealDateIso, effectiveSettings.mealType)

        if (triggerSource == "scheduled") {
            val (eligible, reason) = shouldRunOnDate(effectiveSettings)
            if (!eligible) {
                val st = if (reason.contains("holiday", true)) "skipped_holiday" else "skipped_schedule"
                store.finishExecution(execId, st, reason)
                store.logEvent("INFO", "portal", st, reason)
                return ExecutionResult(execId, st, mode, mealDateIso, effectiveSettings.mealType, reason)
            }
            if (store.isPurchaseCancelled(mealDateIso)) {
                val msg = "Skipped: upcoming purchase for $mealDateIso was cancelled."
                store.finishExecution(execId, "cancelled", msg)
                store.logEvent("INFO", "portal", "cancelled", msg)
                return ExecutionResult(execId, "cancelled", mode, mealDateIso, effectiveSettings.mealType, msg)
            }
        }

        if (mode != "dry_run" && store.hasActivePurchase(mealDateIso)) {
            val msg = "Duplicate prevented: local records already show a regular meal token for $mealDateIso."
            store.finishExecution(execId, "skipped_duplicate", msg)
            store.logEvent("INFO", "portal", "skipped_duplicate", msg)
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, effectiveSettings.mealType, msg)
        }

        if (mode == "auto" && !autoConfirmed) {
            val msg = "Fully automatic mode requires explicit confirmation in Settings (or tap Buy Now manually)."
            store.finishExecution(execId, "cancelled", msg)
            store.logEvent("WARNING", "portal", "cancelled", msg)
            notify("payment_failed", "Automatic Mode Not Confirmed", msg, mealDateIso)
            return ExecutionResult(execId, "cancelled", mode, mealDateIso, effectiveSettings.mealType, msg)
        }

        val maxAttempts = 1 + if (effectiveSettings.retryOnFailure) effectiveSettings.maxRetries else 0
        var lastResult: ExecutionResult? = null

        for (attempt in 1..maxAttempts) {
            try {
                val res = attemptOnce(
                    settings = effectiveSettings,
                    mode = mode,
                    targetDate = targetDate,
                    mealLabel = mealLabel,
                    execId = execId,
                    enforceExactDate = enforceExactDate,
                ).copy(attempts = attempt)
                store.finishExecution(
                    executionId = execId,
                    status = res.status,
                    message = res.message,
                    price = res.price,
                    balanceBefore = res.balanceBefore,
                    balanceAfter = res.balanceAfter,
                    attempts = attempt,
                    mealDate = res.mealDate,
                )
                val lvl = if (res.status in setOf("payment_failed", "cancelled")) "WARNING" else "INFO"
                store.logEvent(lvl, "portal", res.status, res.message)
                return res
            } catch (exc: PortalException) {
                val isTransient = exc is NetworkConnectionException || exc is SiteUnavailableException
                if (isTransient) {
                    val msg = exc.message ?: "Temporary portal error."
                    store.logEvent("WARNING", "portal", "site_error", "Attempt $attempt/$maxAttempts: $msg")
                    lastResult = ExecutionResult(execId, "site_error", mode, mealDateIso, effectiveSettings.mealType, msg, attempts = attempt)
                    if (attempt < maxAttempts) {
                        sleepFn(effectiveSettings.retryDelaySeconds * 1000L)
                        continue
                    }
                    notify("website_unavailable", "Website Unavailable", msg, mealDateIso)
                    break
                }
                val (status, eventType, title) = when (exc) {
                    is InsufficientBalanceException -> Triple("insufficient_balance", "insufficient_balance", "Insufficient Wallet Balance")
                    is TokenUnavailableException -> Triple("unavailable", "unavailable", "Meal Token Unavailable")
                    is SecurityChallengeException -> Triple("login_failed", "login_failed", "Security Challenge Detected")
                    is SessionExpiredException -> Triple("session_expired", "login_failed", "Portal Login Required")
                    is LoginFailedException -> Triple("login_failed", "login_failed", "Portal Login Failed")
                    else -> Triple("error", "website_unavailable", "Meal Automation Error")
                }
                val msg = exc.message ?: status
                store.logEvent("ERROR", "portal", status, msg)
                notify(eventType, title, msg, mealDateIso)
                lastResult = ExecutionResult(execId, status, mode, mealDateIso, effectiveSettings.mealType, msg, attempts = attempt)
                break
            } catch (exc: Exception) {
                val msg = exc.message ?: "Unexpected error during meal automation."
                store.logEvent("ERROR", "portal", "error", msg)
                notify("website_unavailable", "Unexpected Error", msg, mealDateIso)
                lastResult = ExecutionResult(execId, "error", mode, mealDateIso, effectiveSettings.mealType, msg, attempts = attempt)
                break
            }
        }

        val finalRes = lastResult ?: ExecutionResult(execId, "error", mode, mealDateIso, effectiveSettings.mealType, "Unknown failure.")
        store.finishExecution(execId, finalRes.status, finalRes.message, attempts = finalRes.attempts)
        return finalRes
    }

    private fun attemptOnce(
        settings: AppSettings,
        mode: String,
        targetDate: LocalDate,
        mealLabel: String,
        execId: Long,
        enforceExactDate: Boolean,
    ): ExecutionResult {
        val mealDateIso = targetDate.toString()

        // 1. Authenticate (reusing session cookies if still valid).
        val dashResp = ensureAuthenticated(settings)
        val dashSnap = PortalParser.parseDashboard(dashResp.doc)

        // 2. Sync portal transaction history before touching dining form.
        syncPortalHistory(settings)
        if (store.hasPortalMealDeduction(mealDateIso)) {
            val msg = "Duplicate prevented: portal transaction history already shows a completed meal token deduction for $mealDateIso."
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, settings.mealType, msg, balanceBefore = dashSnap.walletBalance)
        }

        // 3. Load /student/dining and parse regular token form only.
        val diningResp = getPage(settings.portalUrl(PortalPaths.DINING))
        checkChallenge(diningResp.doc)
        if (PortalParser.isLoginPage(diningResp.url, diningResp.doc)) {
            throw SessionExpiredException("Session expired while loading Dining Management page.")
        }
        val snap = PortalParser.parseDiningPage(diningResp.doc)

        val summaryMatch = snap.summaryHasDate(targetDate)
        if (summaryMatch != null) {
            store.recordExternalPurchase(mealDateIso, settings.mealType, null, null, snap.walletBalance, "Daily Meal Summary match")
            val msg = "Duplicate prevented: Daily Meal Summary already lists a token for $mealDateIso (${summaryMatch.mealType})."
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, settings.mealType, msg, balanceBefore = snap.walletBalance ?: dashSnap.walletBalance)
        }
        if (snap.alreadyPurchasedHint != null) {
            store.recordExternalPurchase(mealDateIso, settings.mealType, null, null, snap.walletBalance, snap.alreadyPurchasedHint)
            val msg = "Duplicate prevented: ${snap.alreadyPurchasedHint}"
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, settings.mealType, msg, balanceBefore = snap.walletBalance ?: dashSnap.walletBalance)
        }
        if (dashSnap.indicatesAlreadyPurchased) {
            store.recordExternalPurchase(mealDateIso, settings.mealType, null, null, dashSnap.walletBalance, dashSnap.tomorrowsMealStatus)
            val msg = "Duplicate prevented: Dashboard shows Tomorrow's Meal as '${dashSnap.tomorrowsMealStatus}'."
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, settings.mealType, msg, balanceBefore = dashSnap.walletBalance)
        }

        if (!snap.formPresent || snap.formActionUrl.isNullOrBlank()) {
            throw TokenUnavailableException("Regular meal token purchase form was not found on /student/dining.")
        }
        if (snap.csrfToken.isNullOrBlank()) {
            throw SiteUnavailableException("Regular meal purchase form is missing CSRF _token.")
        }
        if (snap.portalMealDate == null) {
            throw PortalException("Could not parse portal purchase date (raw: ${snap.portalMealDateRaw}).")
        }
        if (enforceExactDate && snap.portalMealDate != targetDate) {
            throw DateMismatchException("Portal date is ${snap.portalMealDate}, expected $targetDate.")
        }
        val option = snap.findOption(settings.mealType)
            ?: throw TokenUnavailableException("Meal '${settings.mealType}' is not available on portal.")
        if (option.disabled) {
            throw TokenUnavailableException("Meal option '${option.label}' is disabled.")
        }
        if (!snap.submitEnabled) {
            throw TokenUnavailableException("The regular meal token 'Buy' button is disabled or unavailable.")
        }

        val price = option.price
            ?: snap.mealRate?.let { if (settings.mealType == "both") it * 2.0 else it }
            ?: throw PortalException("Could not determine displayed price for '${option.label}'.")

        val walletBalance = snap.walletBalance ?: dashSnap.walletBalance
        if (walletBalance != null && walletBalance < price) {
            throw InsufficientBalanceException(
                "Insufficient Dining Wallet balance: Tk ${"%.2f".format(walletBalance)} available, " +
                    "but '${option.label}' costs Tk ${"%.2f".format(price)}."
            )
        }

        val walletTxt = walletBalance?.let { "Tk ${"%.2f".format(it)}" } ?: "unknown"
        if (mode == "dry_run") {
            val msg = "Dry-run OK: ${option.label} for $mealDateIso (Tk ${"%.2f".format(price)}; wallet $walletTxt). No purchase submitted."
            notify("dry_run_ok", "Dry-Run Complete", msg, mealDateIso)
            return ExecutionResult(execId, "dry_run_ok", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance)
        }

        if (mode == "semi_auto") {
            store.recordAwaitingConfirmation(mealDateIso, settings.mealType, price, execId, "Awaiting user approval (Buy Now).")
            val msg = "Prepared $mealLabel for $mealDateIso (Tk ${"%.2f".format(price)}, wallet $walletTxt). Tap Buy Now on the notification or inside the app."
            notify("awaiting_confirmation", "Meal Token Ready", msg, mealDateIso)
            return ExecutionResult(execId, "awaiting_confirmation", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance)
        }

        // Fully automatic (or explicit one-tap Buy Now). Reserve atomically BEFORE POST!
        val purchaseId = try {
            store.reservePurchase(mealDateIso, settings.mealType, price, "android_auto", execId, "Reserved before POST (${option.label}).")
        } catch (exc: DuplicatePurchaseException) {
            val msg = exc.message ?: "Duplicate purchase prevented."
            notify("duplicate", "Duplicate Purchase Prevented", msg, mealDateIso)
            return ExecutionResult(execId, "skipped_duplicate", mode, mealDateIso, settings.mealType, msg, balanceBefore = walletBalance)
        }

        val formBody = FormBody.Builder()
            .add("_token", snap.csrfToken)
            .add("meal_type", option.value)
            .build()

        // NEVER retry automatically after this POST without verifying first!
        var postAlert = ""
        var submitError: String? = null
        var challengeAfter = false
        try {
            val postResp = postForm(snap.formActionUrl, formBody, diningResp.url)
            if (PortalParser.detectSecurityChallenge(postResp.doc) != null) {
                challengeAfter = true
            } else {
                postAlert = PortalParser.extractAlerts(postResp.doc, excludeRules = true)
            }
        } catch (exc: Exception) {
            submitError = exc.message
        }

        if (challengeAfter) {
            val msg = "Security challenge appeared after submit. Lock kept for $mealDateIso to prevent duplicate charges; verify manually."
            notify("payment_failed", "Manual Verification Required", msg, mealDateIso)
            return ExecutionResult(execId, "payment_failed", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance)
        }

        val ver = try {
            verifyPurchase(settings, targetDate)
        } catch (exc: Exception) {
            val msg = "Submitted purchase, but verification failed (${exc.message}). Lock kept for $mealDateIso to prevent double-buying; check portal manually."
            notify("payment_failed", "Verification Uncertain", msg, mealDateIso)
            return ExecutionResult(execId, "payment_failed", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance)
        }

        if (ver.verified) {
            store.markPurchaseCompleted(purchaseId, ver.portalReference, ver.walletBalanceAfter, ver.evidence.joinToString("; "), price)
            val balTxt = ver.walletBalanceAfter?.let { " Remaining balance: Tk ${"%.2f".format(it)}." } ?: ""
            val msg = "Verified purchase of $mealLabel for $mealDateIso (Tk ${"%.2f".format(price)}).$balTxt"
            notify("success", "Meal Token Purchased", msg, mealDateIso)
            return ExecutionResult(execId, "success", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance, balanceAfter = ver.walletBalanceAfter)
        }

        val explicitFailure = (postAlert.isNotBlank() && FAILURE_TEXT_REGEX.containsMatchIn(postAlert)) ||
            (ver.matchedTx != null && ver.matchedTx.status.lowercase() in FAILED_STATUSES)

        val msg = if (explicitFailure && !ver.pending && submitError == null) {
            store.markPurchaseFailed(purchaseId, "failed", postAlert.ifBlank { "Portal rejected purchase." })
            "Purchase was not completed: ${postAlert.ifBlank { "No token created on portal." }}"
        } else {
            "Purchase outcome uncertain for $mealDateIso (pending=${ver.pending}, alert=${postAlert.ifBlank { "none" }}, error=${submitError ?: "none"}). Lock kept to prevent duplicate charges."
        }
        notify("payment_failed", "Meal Token Purchase Failed", msg, mealDateIso)
        return ExecutionResult(execId, "payment_failed", mode, mealDateIso, settings.mealType, msg, price = price, balanceBefore = walletBalance, balanceAfter = ver.walletBalanceAfter)
    }

    private fun notify(eventType: String, title: String, message: String, mealDate: String?) {
        try {
            notifier?.notify(eventType, title, message, mealDate = mealDate)
        } catch (_: Exception) {
        }
    }

    companion object {
        fun defaultClient(cookieJar: CookieJar): OkHttpClient =
            OkHttpClient.Builder()
                .cookieJar(cookieJar)
                .followRedirects(true)
                .followSslRedirects(true)
                .connectTimeout(20, TimeUnit.SECONDS)
                .readTimeout(25, TimeUnit.SECONDS)
                .writeTimeout(20, TimeUnit.SECONDS)
                .build()
    }
}
