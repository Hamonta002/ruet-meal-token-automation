package com.ruet.mealtoken.bg

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.core.app.NotificationManagerCompat
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.SettingsRepository
import com.ruet.mealtoken.data.computeTargetMealDate

/**
 * Handles Buy Now, Cancel, and Pause action button taps directly from Android notifications.
 */
class ReminderActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        val mealDate = intent.getStringExtra(EXTRA_MEAL_DATE) ?: computeTargetMealDate().toString()
        val notifId = intent.getIntExtra(EXTRA_NOTIFICATION_ID, NotificationHelper.REMINDER_NOTIFICATION_ID)
        val db = AppDatabaseHelper(context)
        val settingsRepo = SettingsRepository(context)
        val notifier = NotificationHelper(context, db)
        val scheduler = AlarmScheduler(context)

        NotificationManagerCompat.from(context).cancel(notifId)

        when (action) {
            ACTION_BUY_NOW -> {
                val expectedDate = computeTargetMealDate().toString()
                if (mealDate != expectedDate) {
                    notifier.notify(
                        "cancelled",
                        "Reminder Expired",
                        "This reminder was for $mealDate (current target is $expectedDate).",
                        mealDate = mealDate,
                    )
                    return
                }
                if (db.hasActivePurchase(mealDate)) {
                    notifier.notify(
                        "duplicate",
                        "Already Purchased",
                        "A regular meal token already exists for $mealDate.",
                        mealDate = mealDate,
                    )
                    return
                }
                db.clearUpcomingCancellation(mealDate)
                db.logEvent("INFO", "notification", "buy_now", "Immediate Buy Now tapped for $mealDate.")
                ScheduledAlarmReceiver.enqueuePurchaseWork(
                    context = context,
                    triggerSource = "notification_buy_now",
                    modeOverride = "auto",
                    mealDate = mealDate,
                    singleRunConfirmAuto = true,
                )
            }

            ACTION_CANCEL -> {
                db.cancelUpcomingPurchase(mealDate, "Cancelled from Android notification.")
                scheduler.scheduleNext(settingsRepo.load(), db = db)
                db.logEvent("INFO", "notification", "cancelled", "Cancelled upcoming purchase for $mealDate.")
                notifier.notify(
                    "cancelled",
                    "Upcoming Purchase Cancelled",
                    "Skipped upcoming meal token purchase for $mealDate.",
                    mealDate = mealDate,
                )
            }

            ACTION_PAUSE -> {
                val current = settingsRepo.load()
                val updated = current.copy(scheduleEnabled = false)
                settingsRepo.save(updated)
                scheduler.cancelAll()
                db.logEvent("INFO", "notification", "paused", "Daily schedule paused from Android notification.")
                notifier.notify(
                    "paused",
                    "Schedule Paused",
                    "Daily meal token automation is paused. Re-enable anytime inside the app.",
                    mealDate = mealDate,
                )
            }
        }
    }

    companion object {
        const val ACTION_BUY_NOW = "com.ruet.mealtoken.ACTION_BUY_NOW"
        const val ACTION_CANCEL = "com.ruet.mealtoken.ACTION_CANCEL"
        const val ACTION_PAUSE = "com.ruet.mealtoken.ACTION_PAUSE"
        const val EXTRA_MEAL_DATE = "extra_meal_date"
        const val EXTRA_MEAL_TYPE = "extra_meal_type"
        const val EXTRA_NOTIFICATION_ID = "extra_notification_id"
    }
}
