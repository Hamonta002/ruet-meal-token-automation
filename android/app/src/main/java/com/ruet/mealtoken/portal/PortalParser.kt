package com.ruet.mealtoken.portal

import com.ruet.mealtoken.data.PortalTxRow
import org.jsoup.Jsoup
import org.jsoup.nodes.Document
import org.jsoup.nodes.Element
import java.net.URI
import java.time.LocalDate
import java.time.format.DateTimeFormatter
import java.util.Locale

/**
 * Pure Jsoup parser matching the verified live RUET Student Portal DOM.
 * Regular meal token selection is strictly scoped to /student/dining/token so
 * Guest Coupon (which shares name="meal_type" and has a misconfigured label) is never touched.
 */
object PortalParser {
    private val AMOUNT_REGEX = Regex("(?:Tk\\.?|BDT|৳)?\\s*([0-9][0-9,]*(?:\\.[0-9]{1,2})?)", RegexOption.IGNORE_CASE)
    private val ISO_DATE_REGEX = Regex("\\b(\\d{4}-\\d{2}-\\d{2})\\b")
    private val DMY_MONTH_REGEX = Regex("\\b(\\d{1,2}\\s+[A-Za-z]{3,9}\\s+\\d{4})\\b")
    private val MEAL_TOKEN_NOTE_REGEX = Regex("meal\\s+token", RegexOption.IGNORE_CASE)
    private val ALREADY_PURCHASED_REGEX = Regex("already\\s+(purchased|bought|booked)|token\\s+(already\\s+)?purchased", RegexOption.IGNORE_CASE)
    private val OTP_TEXT_REGEX = Regex("\\b(one[- ]time password|enter (?:the )?(?:otp|verification code)|two[- ]factor|2fa|mfa)\\b", RegexOption.IGNORE_CASE)
    private val CAPTCHA_TEXT_REGEX = Regex("\\b(verify you are human|complete the captcha|i am not a robot)\\b", RegexOption.IGNORE_CASE)

    private val DMY_SHORT = DateTimeFormatter.ofPattern("d MMM yyyy", Locale.ENGLISH)
    private val DMY_LONG = DateTimeFormatter.ofPattern("d MMMM yyyy", Locale.ENGLISH)

    fun parseHtml(html: String, baseUrl: String): Document = Jsoup.parse(html, baseUrl)

    fun parseAmount(text: String?): Double? {
        if (text.isNullOrBlank()) return null
        val match = AMOUNT_REGEX.find(text) ?: return null
        return match.groupValues[1].replace(",", "").toDoubleOrNull()
    }

    fun parsePortalDate(text: String?): LocalDate? {
        if (text.isNullOrBlank()) return null
        val cleaned = text.trim().replace(Regex("\\s+"), " ")
        ISO_DATE_REGEX.find(cleaned)?.let { match ->
            try {
                return LocalDate.parse(match.groupValues[1])
            } catch (_: Exception) {
            }
        }
        DMY_MONTH_REGEX.find(cleaned)?.let { match ->
            val token = match.groupValues[1]
            for (fmt in listOf(DMY_SHORT, DMY_LONG)) {
                try {
                    return LocalDate.parse(token, fmt)
                } catch (_: Exception) {
                }
            }
        }
        return null
    }

    fun detectSecurityChallenge(doc: Document): String? {
        if (doc.select("iframe[src*=recaptcha], .g-recaptcha, [data-sitekey]").isNotEmpty()) {
            return "CAPTCHA (reCAPTCHA)"
        }
        if (doc.select("iframe[src*=hcaptcha], .h-captcha").isNotEmpty()) {
            return "CAPTCHA (hCaptcha)"
        }
        if (doc.select("iframe[src*=challenges.cloudflare], .cf-turnstile").isNotEmpty()) {
            return "CAPTCHA (Cloudflare Turnstile)"
        }
        val visibleInputs = doc.select("input").filter { !it.attr("type").equals("hidden", ignoreCase = true) }
        if (visibleInputs.any { it.attr("name").contains("captcha", true) || it.id().contains("captcha", true) }) {
            return "CAPTCHA input"
        }
        if (visibleInputs.any {
                it.attr("name").contains("otp", true) ||
                    it.id().contains("otp", true) ||
                    it.attr("autocomplete").equals("one-time-code", ignoreCase = true)
            }
        ) {
            return "OTP / MFA verification"
        }
        val bodyText = doc.body()?.text().orEmpty()
        if (CAPTCHA_TEXT_REGEX.containsMatchIn(bodyText)) return "CAPTCHA / human verification"
        if (OTP_TEXT_REGEX.containsMatchIn(bodyText)) return "OTP / MFA verification"
        return null
    }

    fun isLoginPage(url: String, doc: Document): Boolean {
        val path = try {
            URI(url).path?.trimEnd('/')?.lowercase().orEmpty()
        } catch (_: Exception) {
            ""
        }
        if (path == PortalPaths.LOGIN) return true
        val hasEmail = doc.select("input#email[name=email]").isNotEmpty()
        val hasPassword = doc.select("input#password[name=password]").isNotEmpty()
        return hasEmail && hasPassword
    }

    fun isAuthenticatedPage(url: String, doc: Document): Boolean {
        if (isLoginPage(url, doc)) return false
        val hasSidebar = doc.select("#layout-menu").isNotEmpty()
        val hasLogout = doc.select("form").any { it.attr("action").trimEnd('/').endsWith("/logout") }
        return hasSidebar || hasLogout
    }

    fun parseLoginForm(doc: Document): LoginFormInfo? {
        val form = doc.select("form").firstOrNull {
            it.attr("method").equals("post", ignoreCase = true) &&
                it.attr("action").trimEnd('/').endsWith("/login")
        } ?: doc.select("form").firstOrNull {
            it.select("input#email[name=email]").isNotEmpty() &&
                it.select("input#password[name=password]").isNotEmpty()
        } ?: return null

        val actionUrl = form.absUrl("action").ifBlank { return null }
        val csrf = form.selectFirst("input[name=_token]")?.attr("value").orEmpty()
        val hasRemember = form.select("input#remember_me[name=remember]").isNotEmpty()
        return LoginFormInfo(actionUrl = actionUrl, csrfToken = csrf, hasRememberMe = hasRemember)
    }

    fun extractAlerts(doc: Document, excludeRules: Boolean = false): String {
        val msgs = mutableListOf<String>()
        for (el in doc.select(".alert, .invalid-feedback, [role=alert]")) {
            val txt = el.text().replace(Regex("\\s+"), " ").trim()
            if (txt.isEmpty()) continue
            if (excludeRules && txt.lowercase().contains("rule: you may purchase")) continue
            if (txt !in msgs) msgs.add(txt.take(220))
            if (msgs.size >= 5) break
        }
        return msgs.joinToString("; ")
    }

    fun parseDashboard(doc: Document): DashboardSnapshot {
        var wallet: Double? = null
        var tomorrow: String? = null
        var hallFee: String? = null
        for (col in doc.select(".card .card-body .row.text-center .col-md-4")) {
            val label = col.selectFirst("p.text-muted")?.text()?.trim()?.lowercase().orEmpty()
            val value = col.selectFirst("p.fw-bold")?.text()?.trim().orEmpty()
            when {
                label.contains("dining wallet") -> wallet = parseAmount(value)
                label.contains("tomorrow") -> tomorrow = value.ifEmpty { null }
                label.contains("hall fee") -> hallFee = value.ifEmpty { null }
            }
        }
        return DashboardSnapshot(wallet, tomorrow, hallFee)
    }

    private fun findRegularTokenForm(doc: Document): Element? {
        return doc.select("form").firstOrNull {
            it.attr("method").equals("post", ignoreCase = true) &&
                it.attr("action").trimEnd('/').endsWith(PortalPaths.DINING_TOKEN_SUBMIT)
        }
    }

    fun parseDiningPage(doc: Document): DiningPageSnapshot {
        var wallet: Double? = null
        var mealRate: Double? = null
        for (card in doc.select(".card")) {
            val h5 = card.selectFirst("h5")?.text()?.trim()?.lowercase().orEmpty()
            if (h5.contains("dining wallet")) {
                wallet = parseAmount(card.selectFirst("h2")?.text())
                mealRate = card.select("p")
                    .firstOrNull { it.text().lowercase().contains("meal rate") }
                    ?.let { parseAmount(it.text()) }
                break
            }
        }

        val form = findRegularTokenForm(doc)
        var dateRaw: String? = null
        var csrfToken: String? = null
        var formActionUrl: String? = null
        var submitEnabled = false
        val options = mutableListOf<MealOption>()

        if (form != null) {
            formActionUrl = form.absUrl("action").ifBlank { form.attr("action") }
            csrfToken = form.selectFirst("input[name=_token]")?.attr("value")?.ifBlank { null }
            dateRaw = form.selectFirst("input[type=text][disabled]")?.attr("value")?.trim()?.ifBlank { null }
            val select = form.selectFirst("select#meal_type[name=meal_type]")
                ?: form.selectFirst("select[name=meal_type]")
            if (select != null) {
                val selectDisabled = select.hasAttr("disabled")
                for (opt in select.select("option")) {
                    val label = opt.text().replace(Regex("\\s+"), " ").trim()
                    options.add(
                        MealOption(
                            value = opt.attr("value"),
                            label = label,
                            price = parseAmount(label),
                            disabled = selectDisabled || opt.hasAttr("disabled"),
                        )
                    )
                }
            }
            val submitBtn = form.selectFirst("button[type=submit]")
            submitEnabled = submitBtn != null &&
                !submitBtn.hasAttr("disabled") &&
                !submitBtn.attr("aria-disabled").equals("true", ignoreCase = true)
        }

        var alreadyHint: String? = null
        for (card in doc.select(".card")) {
            val title = card.selectFirst("h5, .card-title")?.text()?.trim()?.lowercase().orEmpty()
            if (title.contains("purchase next-day meal")) {
                val text = card.text().replace(Regex("\\s+"), " ").trim()
                if (ALREADY_PURCHASED_REGEX.containsMatchIn(text)) {
                    alreadyHint = text.take(220)
                }
                break
            }
        }

        val summaryRows = mutableListOf<SummaryRow>()
        for (table in doc.select("table")) {
            val headers = table.select("thead th").map { it.text().trim().lowercase() }
            val dateIdx = headers.indexOf("date")
            val mealIdx = headers.indexOf("meal type")
            val tokensIdx = headers.indexOf("tokens")
            val totalIdx = headers.indexOf("total")
            if (dateIdx != -1 && mealIdx != -1 && tokensIdx != -1) {
                for (tr in table.select("tbody tr")) {
                    val cells = tr.select("td").map { it.text().replace(Regex("\\s+"), " ").trim() }
                    if (cells.size >= 2) {
                        summaryRows.add(
                            SummaryRow(
                                dateRaw = cells.getOrElse(dateIdx) { "" },
                                mealType = cells.getOrElse(mealIdx) { "" },
                                tokens = cells.getOrElse(tokensIdx) { "" },
                                total = if (totalIdx != -1) cells.getOrElse(totalIdx) { "" } else "",
                            )
                        )
                    }
                }
                break
            }
        }

        return DiningPageSnapshot(
            walletBalance = wallet,
            mealRate = mealRate,
            portalMealDate = parsePortalDate(dateRaw),
            portalMealDateRaw = dateRaw,
            formPresent = form != null,
            formActionUrl = formActionUrl,
            csrfToken = csrfToken,
            submitEnabled = submitEnabled,
            options = options,
            summaryRows = summaryRows,
            barcodePresent = doc.select("img.meal-token-barcode").isNotEmpty(),
            alreadyPurchasedHint = alreadyHint,
        )
    }

    fun parseTransactions(doc: Document): List<PortalTxRow> {
        for (table in doc.select("table")) {
            val headers = table.select("thead th").map { it.text().trim().lowercase() }
            val dateIdx = headers.indexOf("date")
            val typeIdx = headers.indexOf("type")
            val methodIdx = headers.indexOf("method")
            val amountIdx = headers.indexOf("amount")
            val statusIdx = headers.indexOf("status")
            val balanceIdx = headers.indexOf("balance")
            val noteIdx = headers.indexOf("note")
            if (dateIdx != -1 && typeIdx != -1 && statusIdx != -1) {
                val out = mutableListOf<PortalTxRow>()
                for (tr in table.select("tbody tr")) {
                    val cells = tr.select("td").map { it.text().replace(Regex("\\s+"), " ").trim() }
                    if (cells.size < 3) continue
                    val note = if (noteIdx != -1) cells.getOrElse(noteIdx) { "" } else ""
                    val extractedDate = if (MEAL_TOKEN_NOTE_REGEX.containsMatchIn(note)) {
                        parsePortalDate(note)?.toString()
                    } else {
                        null
                    }
                    out.add(
                        PortalTxRow(
                            txDate = cells.getOrElse(dateIdx) { "" },
                            txType = cells.getOrElse(typeIdx) { "" },
                            method = if (methodIdx != -1) cells.getOrElse(methodIdx) { "" } else "",
                            amount = if (amountIdx != -1) parseAmount(cells.getOrElse(amountIdx) { "" }) else null,
                            status = cells.getOrElse(statusIdx) { "" },
                            balanceAfter = if (balanceIdx != -1) parseAmount(cells.getOrElse(balanceIdx) { "" }) else null,
                            note = note,
                            extractedMealDate = extractedDate,
                        )
                    )
                }
                return out
            }
        }
        return emptyList()
    }
}
