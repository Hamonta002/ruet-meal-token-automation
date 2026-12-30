package com.ruet.mealtoken.portal

import com.ruet.mealtoken.data.PortalTxRow
import java.time.LocalDate

object PortalPaths {
    const val LOGIN = "/login"
    const val DASHBOARD = "/dashboard"
    const val DINING = "/student/dining"
    const val DINING_TOKEN_SUBMIT = "/student/dining/token"
    const val DINING_TRANSACTIONS = "/student/dining/transactions"
}

open class PortalException(message: String, cause: Throwable? = null) : RuntimeException(message, cause)
class NetworkConnectionException(message: String, cause: Throwable? = null) : PortalException(message, cause)
class SiteUnavailableException(message: String, cause: Throwable? = null) : PortalException(message, cause)
class SecurityChallengeException(message: String) : PortalException(message)
class SessionExpiredException(message: String) : PortalException(message)
class LoginFailedException(message: String) : PortalException(message)
class TokenUnavailableException(message: String) : PortalException(message)
class InsufficientBalanceException(message: String) : PortalException(message)
class DateMismatchException(message: String) : PortalException(message)

interface PortalNotifier {
    fun notify(
        eventType: String,
        title: String? = null,
        message: String,
        dedupeKey: String? = null,
        mealDate: String? = null,
        scheduledFor: String? = null,
    ): Boolean
}

data class LoginFormInfo(
    val actionUrl: String,
    val csrfToken: String,
    val hasRememberMe: Boolean,
)

data class DashboardSnapshot(
    val walletBalance: Double?,
    val tomorrowsMealStatus: String?,
    val nextHallFeeDue: String?,
) {
    val indicatesAlreadyPurchased: Boolean
        get() {
            val norm = tomorrowsMealStatus?.trim()?.lowercase().orEmpty()
            return norm.isNotEmpty() && !norm.contains("not purchased") && !norm.contains("no meal")
        }
}

data class MealOption(
    val value: String,
    val label: String,
    val price: Double?,
    val disabled: Boolean,
)

data class SummaryRow(
    val dateRaw: String,
    val mealType: String,
    val tokens: String,
    val total: String,
)

data class DiningPageSnapshot(
    val walletBalance: Double?,
    val mealRate: Double?,
    val portalMealDate: LocalDate?,
    val portalMealDateRaw: String?,
    val formPresent: Boolean,
    val formActionUrl: String?,
    val csrfToken: String?,
    val submitEnabled: Boolean,
    val options: List<MealOption>,
    val summaryRows: List<SummaryRow>,
    val barcodePresent: Boolean,
    val alreadyPurchasedHint: String?,
) {
    fun findOption(mealType: String): MealOption? {
        val target = mealType.trim().lowercase()
        return options.firstOrNull { it.value.trim().lowercase() == target }
    }

    fun summaryHasDate(targetDate: LocalDate): SummaryRow? =
        summaryRows.firstOrNull { PortalParser.parsePortalDate(it.dateRaw) == targetDate }
}

data class VerificationResult(
    val verified: Boolean,
    val pending: Boolean,
    val evidence: List<String>,
    val walletBalanceAfter: Double?,
    val portalReference: String?,
    val matchedTx: PortalTxRow?,
    val summaryRow: SummaryRow?,
    val barcodePresent: Boolean,
)

data class ExecutionResult(
    val executionId: Long,
    val status: String,
    val mode: String,
    val mealDate: String?,
    val mealType: String,
    val message: String,
    val price: Double? = null,
    val balanceBefore: Double? = null,
    val balanceAfter: Double? = null,
    val attempts: Int = 1,
)
