package com.ruet.mealtoken.data

import android.content.Context
import java.time.DayOfWeek
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.LocalTime
import java.time.format.DateTimeFormatter

object PortalDefaults {
    const val DEFAULT_BASE_URL = "https://students.ruet.ac.bd"
    const val MIN_REMINDER_MINUTES = 1
    const val MAX_REMINDER_MINUTES = 1440

    val VALID_MEALS = listOf("lunch", "dinner", "both")
    val VALID_MODES = listOf("semi_auto", "auto")
    val VALID_WEEKDAYS = listOf("mon", "tue", "wed", "thu", "fri", "sat", "sun")
    val REMINDER_PRESETS = listOf(5, 10, 15, 30)

    val MEAL_LABELS = mapOf(
        "lunch" to "Lunch",
        "dinner" to "Dinner",
        "both" to "Lunch & Dinner",
    )

    fun dayKey(dayOfWeek: DayOfWeek): String = when (dayOfWeek) {
        DayOfWeek.MONDAY -> "mon"
        DayOfWeek.TUESDAY -> "tue"
        DayOfWeek.WEDNESDAY -> "wed"
        DayOfWeek.THURSDAY -> "thu"
        DayOfWeek.FRIDAY -> "fri"
        DayOfWeek.SATURDAY -> "sat"
        DayOfWeek.SUNDAY -> "sun"
    }
}

data class AppSettings(
    val baseUrl: String = PortalDefaults.DEFAULT_BASE_URL,
    val username: String = "",
    val mealType: String = "lunch",
    val purchaseMode: String = "semi_auto",
    val autoModeConfirmed: Boolean = false,
    val scheduleEnabled: Boolean = false,
    val scheduleTime: String = "20:00",
    val scheduleDays: Set<String> = PortalDefaults.VALID_WEEKDAYS.toSet(),
    val skipHolidays: Boolean = true,
    val holidays: Set<String> = emptySet(),
    val notificationsEnabled: Boolean = true,
    val advanceNotificationsEnabled: Boolean = true,
    val reminderMinutesBefore: Int = 10,
    val secondReminder5Min: Boolean = false,
    val retryOnFailure: Boolean = true,
    val maxRetries: Int = 3,
    val retryDelaySeconds: Int = 20,
) {
    fun normalizedBaseUrl(): String = baseUrl.trim().trimEnd('/')

    fun portalUrl(path: String): String = "${normalizedBaseUrl()}$path"

    fun validate(): String? {
        val url = normalizedBaseUrl()
        if (!url.startsWith("https://") || url.length <= "https://".length) {
            return "Website URL must start with https://"
        }
        if (mealType !in PortalDefaults.VALID_MEALS) {
            return "Invalid meal type: $mealType"
        }
        if (purchaseMode !in PortalDefaults.VALID_MODES) {
            return "Invalid purchase mode: $purchaseMode"
        }
        if (!TIME_REGEX.matches(scheduleTime)) {
            return "Schedule time must use 24-hour HH:MM format (e.g. 20:00)."
        }
        if (scheduleDays.isEmpty() || scheduleDays.any { it !in PortalDefaults.VALID_WEEKDAYS }) {
            return "Select at least one weekday."
        }
        for (h in holidays) {
            if (!DATE_REGEX.matches(h)) {
                return "Invalid holiday date '$h'. Use YYYY-MM-DD."
            }
            try {
                LocalDate.parse(h)
            } catch (_: Exception) {
                return "Invalid calendar holiday date '$h'."
            }
        }
        if (reminderMinutesBefore !in PortalDefaults.MIN_REMINDER_MINUTES..PortalDefaults.MAX_REMINDER_MINUTES) {
            return "Reminder lead time must be between 1 and 1440 minutes."
        }
        if (maxRetries !in 0..5) {
            return "Max retries must be between 0 and 5."
        }
        if (retryDelaySeconds !in 1..300) {
            return "Retry delay must be between 1 and 300 seconds."
        }
        return null
    }

    fun parsedScheduleTime(): LocalTime = LocalTime.parse(scheduleTime, TIME_FMT)

    companion object {
        private val TIME_REGEX = Regex("^(?:[01]\\d|2[0-3]):[0-5]\\d$")
        private val DATE_REGEX = Regex("^\\d{4}-\\d{2}-\\d{2}$")
        private val TIME_FMT = DateTimeFormatter.ofPattern("HH:mm")
    }
}

fun computeTargetMealDate(runDate: LocalDate = LocalDate.now()): LocalDate = runDate.plusDays(1)

fun computeReminderLeadMinutes(settings: AppSettings): List<Int> {
    if (!settings.notificationsEnabled || !settings.advanceNotificationsEnabled) return emptyList()
    val set = linkedSetOf(settings.reminderMinutesBefore)
    if (settings.secondReminder5Min) set.add(5)
    return set.sortedDescending()
}

fun shouldRunOnDate(settings: AppSettings, runDate: LocalDate = LocalDate.now()): Pair<Boolean, String> {
    val key = PortalDefaults.dayKey(runDate.dayOfWeek)
    if (key !in settings.scheduleDays) {
        return false to "Skipped: ${key.uppercase()} is not in schedule days."
    }
    if (settings.skipHolidays && settings.holidays.isNotEmpty()) {
        val mealDateIso = computeTargetMealDate(runDate).toString()
        if (mealDateIso in settings.holidays) {
            return false to "Skipped: target meal date $mealDateIso is a holiday."
        }
    }
    return true to "Eligible to run."
}

fun nextScheduledDateTime(
    settings: AppSettings,
    now: LocalDateTime = LocalDateTime.now(),
): LocalDateTime? {
    if (!settings.scheduleEnabled) return null
    val targetTime = settings.parsedScheduleTime()
    for (offset in 0L..365L) {
        val candidateDate = now.toLocalDate().plusDays(offset)
        val candidateDt = LocalDateTime.of(candidateDate, targetTime)
        if (!candidateDt.isAfter(now)) continue
        if (shouldRunOnDate(settings, candidateDate).first) {
            return candidateDt
        }
    }
    return null
}

fun nextReminderDateTimes(
    settings: AppSettings,
    now: LocalDateTime = LocalDateTime.now(),
): List<Pair<Int, LocalDateTime>> {
    val runDt = nextScheduledDateTime(settings, now) ?: return emptyList()
    return computeReminderLeadMinutes(settings)
        .map { lead -> lead to runDt.minusMinutes(lead.toLong()) }
}

/**
 * Non-sensitive configuration persistence in SharedPreferences.
 * Passwords are NEVER stored here — use SecureCredentialStore instead.
 */
class SettingsRepository(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun load(): AppSettings {
        val daysRaw = prefs.getString(KEY_DAYS, null)
        val days = if (daysRaw.isNullOrBlank()) {
            PortalDefaults.VALID_WEEKDAYS.toSet()
        } else {
            daysRaw.split(",").map { it.trim().lowercase() }.filter { it in PortalDefaults.VALID_WEEKDAYS }.toSet()
                .ifEmpty { PortalDefaults.VALID_WEEKDAYS.toSet() }
        }
        val holidaysRaw = prefs.getString(KEY_HOLIDAYS, "") ?: ""
        val holidays = holidaysRaw.split(",", "\n")
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .toSet()

        return AppSettings(
            baseUrl = prefs.getString(KEY_BASE_URL, PortalDefaults.DEFAULT_BASE_URL) ?: PortalDefaults.DEFAULT_BASE_URL,
            username = prefs.getString(KEY_USERNAME, "") ?: "",
            mealType = prefs.getString(KEY_MEAL, "lunch") ?: "lunch",
            purchaseMode = prefs.getString(KEY_MODE, "semi_auto") ?: "semi_auto",
            autoModeConfirmed = prefs.getBoolean(KEY_AUTO_CONFIRMED, false),
            scheduleEnabled = prefs.getBoolean(KEY_SCHED_ENABLED, false),
            scheduleTime = prefs.getString(KEY_SCHED_TIME, "20:00") ?: "20:00",
            scheduleDays = days,
            skipHolidays = prefs.getBoolean(KEY_SKIP_HOLIDAYS, true),
            holidays = holidays,
            notificationsEnabled = prefs.getBoolean(KEY_NOTIFICATIONS, true),
            advanceNotificationsEnabled = prefs.getBoolean(KEY_ADV_NOTIFICATIONS, true),
            reminderMinutesBefore = prefs.getInt(KEY_REMINDER_MIN, 10),
            secondReminder5Min = prefs.getBoolean(KEY_SECOND_5, false),
            retryOnFailure = prefs.getBoolean(KEY_RETRY, true),
            maxRetries = prefs.getInt(KEY_MAX_RETRIES, 3),
            retryDelaySeconds = prefs.getInt(KEY_RETRY_DELAY, 20),
        )
    }

    fun save(settings: AppSettings) {
        val err = settings.validate()
        require(err == null) { err ?: "Invalid settings" }
        prefs.edit()
            .putString(KEY_BASE_URL, settings.normalizedBaseUrl())
            .putString(KEY_USERNAME, settings.username.trim())
            .putString(KEY_MEAL, settings.mealType)
            .putString(KEY_MODE, settings.purchaseMode)
            .putBoolean(KEY_AUTO_CONFIRMED, settings.autoModeConfirmed)
            .putBoolean(KEY_SCHED_ENABLED, settings.scheduleEnabled)
            .putString(KEY_SCHED_TIME, settings.scheduleTime)
            .putString(KEY_DAYS, settings.scheduleDays.sorted().joinToString(","))
            .putBoolean(KEY_SKIP_HOLIDAYS, settings.skipHolidays)
            .putString(KEY_HOLIDAYS, settings.holidays.sorted().joinToString("\n"))
            .putBoolean(KEY_NOTIFICATIONS, settings.notificationsEnabled)
            .putBoolean(KEY_ADV_NOTIFICATIONS, settings.advanceNotificationsEnabled)
            .putInt(KEY_REMINDER_MIN, settings.reminderMinutesBefore)
            .putBoolean(KEY_SECOND_5, settings.secondReminder5Min)
            .putBoolean(KEY_RETRY, settings.retryOnFailure)
            .putInt(KEY_MAX_RETRIES, settings.maxRetries)
            .putInt(KEY_RETRY_DELAY, settings.retryDelaySeconds)
            .apply()
    }

    companion object {
        private const val PREFS_NAME = "ruet_meal_settings"
        private const val KEY_BASE_URL = "base_url"
        private const val KEY_USERNAME = "username"
        private const val KEY_MEAL = "meal_type"
        private const val KEY_MODE = "purchase_mode"
        private const val KEY_AUTO_CONFIRMED = "auto_mode_confirmed"
        private const val KEY_SCHED_ENABLED = "schedule_enabled"
        private const val KEY_SCHED_TIME = "schedule_time"
        private const val KEY_DAYS = "schedule_days"
        private const val KEY_SKIP_HOLIDAYS = "skip_holidays"
        private const val KEY_HOLIDAYS = "holidays"
        private const val KEY_NOTIFICATIONS = "notifications_enabled"
        private const val KEY_ADV_NOTIFICATIONS = "advance_notifications_enabled"
        private const val KEY_REMINDER_MIN = "reminder_minutes_before"
        private const val KEY_SECOND_5 = "second_reminder_5min"
        private const val KEY_RETRY = "retry_on_failure"
        private const val KEY_MAX_RETRIES = "max_retries"
        private const val KEY_RETRY_DELAY = "retry_delay_seconds"
    }
}
