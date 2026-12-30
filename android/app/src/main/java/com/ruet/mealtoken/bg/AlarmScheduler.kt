package com.ruet.mealtoken.bg

import android.app.AlarmManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.AppSettings
import com.ruet.mealtoken.data.SettingsRepository
import com.ruet.mealtoken.data.computeReminderLeadMinutes
import com.ruet.mealtoken.data.computeTargetMealDate
import com.ruet.mealtoken.data.shouldRunOnDate
import java.time.LocalDateTime
import java.time.ZoneId

data class PlannedAlarm(
    val action: String,
    val triggerAt: LocalDateTime,
    val scheduledDt: LocalDateTime,
    val mealDate: String,
    val leadMinutes: Int,
) {
    fun friendlyLabel(): String = when (action) {
        ScheduledAlarmReceiver.ACTION_REMINDER -> "Reminder • ${leadMinutes}m before"
        ScheduledAlarmReceiver.ACTION_EXECUTE -> "Scheduled Purchase"
        else -> action.substringAfterLast('.')
    }
}

/**
 * Pure alarm planner shared between AlarmScheduler and unit tests.
 * Finds the single earliest upcoming reminder or purchase execution event after `now`,
 * skipping any meal date that is already purchased or cancelled.
 */
fun computeNextAlarm(
    settings: AppSettings,
    now: LocalDateTime = LocalDateTime.now(),
    skipMealDate: (String) -> Boolean = { false },
): PlannedAlarm? {
    if (!settings.scheduleEnabled) return null
    val targetTime = settings.parsedScheduleTime()
    val leads = computeReminderLeadMinutes(settings)
    var earliest: PlannedAlarm? = null

    for (offset in 0L..366L) {
        val runDate = now.toLocalDate().plusDays(offset)
        if (!shouldRunOnDate(settings, runDate).first) continue
        val scheduledDt = LocalDateTime.of(runDate, targetTime)
        val mealDateIso = computeTargetMealDate(runDate).toString()
        if (skipMealDate(mealDateIso)) continue

        for (lead in leads) {
            val remDt = scheduledDt.minusMinutes(lead.toLong())
            if (remDt.isAfter(now)) {
                val cand = PlannedAlarm(
                    action = ScheduledAlarmReceiver.ACTION_REMINDER,
                    triggerAt = remDt,
                    scheduledDt = scheduledDt,
                    mealDate = mealDateIso,
                    leadMinutes = lead,
                )
                if (earliest == null || cand.triggerAt.isBefore(earliest.triggerAt)) {
                    earliest = cand
                }
            }
        }
        if (scheduledDt.isAfter(now)) {
            val cand = PlannedAlarm(
                action = ScheduledAlarmReceiver.ACTION_EXECUTE,
                triggerAt = scheduledDt,
                scheduledDt = scheduledDt,
                mealDate = mealDateIso,
                leadMinutes = 0,
            )
            if (earliest == null || cand.triggerAt.isBefore(earliest.triggerAt)) {
                earliest = cand
            }
        }
        if (earliest != null && offset >= 1L) break
    }
    return earliest
}

class AlarmScheduler(private val context: Context) {
    private val alarmManager = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager

    fun canScheduleExact(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            alarmManager.canScheduleExactAlarms()
        } else {
            true
        }
    }

    fun cancelAll() {
        val pi = PendingIntent.getBroadcast(
            context,
            ALARM_REQUEST_CODE,
            Intent(context, ScheduledAlarmReceiver::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_NO_CREATE,
        )
        if (pi != null) {
            alarmManager.cancel(pi)
            pi.cancel()
        }
    }

    fun scheduleNext(
        settings: AppSettings = SettingsRepository(context).load(),
        after: LocalDateTime = LocalDateTime.now(),
        db: AppDatabaseHelper = AppDatabaseHelper(context),
    ): PlannedAlarm? {
        cancelAll()
        val next = computeNextAlarm(settings, after) { mealDate ->
            db.hasActivePurchase(mealDate) || db.isPurchaseCancelled(mealDate)
        } ?: return null
        val epochMs = next.triggerAt.atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()

        val intent = Intent(context, ScheduledAlarmReceiver::class.java).apply {
            action = next.action
            putExtra(EXTRA_SCHEDULED_ISO, next.scheduledDt.toString())
            putExtra(EXTRA_MEAL_DATE, next.mealDate)
            putExtra(EXTRA_LEAD_MINUTES, next.leadMinutes)
        }
        val pi = PendingIntent.getBroadcast(
            context,
            ALARM_REQUEST_CODE,
            intent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )

        try {
            if (canScheduleExact()) {
                alarmManager.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, epochMs, pi)
            } else {
                alarmManager.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, epochMs, pi)
            }
        } catch (_: SecurityException) {
            alarmManager.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, epochMs, pi)
        }
        return next
    }

    companion object {
        private const val ALARM_REQUEST_CODE = 3001
        const val EXTRA_SCHEDULED_ISO = "scheduled_iso"
        const val EXTRA_MEAL_DATE = "meal_date"
        const val EXTRA_LEAD_MINUTES = "lead_minutes"
    }
}
