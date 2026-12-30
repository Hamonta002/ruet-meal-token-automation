package com.ruet.mealtoken.bg

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.workDataOf
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.SettingsRepository
import com.ruet.mealtoken.data.shouldRunOnDate
import java.time.Duration
import java.time.LocalDateTime

class ScheduledAlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        val action = intent.action ?: return
        val settingsRepo = SettingsRepository(context)
        val settings = settingsRepo.load()
        val db = AppDatabaseHelper(context)
        val scheduler = AlarmScheduler(context)

        when (action) {
            Intent.ACTION_BOOT_COMPLETED,
            Intent.ACTION_TIME_CHANGED,
            Intent.ACTION_TIMEZONE_CHANGED,
            Intent.ACTION_MY_PACKAGE_REPLACED,
            -> {
                scheduler.scheduleNext(settings)
                return
            }
        }

        if (!settings.scheduleEnabled) {
            scheduler.cancelAll()
            return
        }

        val scheduledIso = intent.getStringExtra(AlarmScheduler.EXTRA_SCHEDULED_ISO)
        val mealDate = intent.getStringExtra(AlarmScheduler.EXTRA_MEAL_DATE)
        val leadMinutes = intent.getIntExtra(AlarmScheduler.EXTRA_LEAD_MINUTES, 0)
        val scheduledDt = scheduledIso?.let {
            try {
                LocalDateTime.parse(it)
            } catch (_: Exception) {
                null
            }
        }

        if (scheduledDt != null && mealDate != null) {
            val eligible = shouldRunOnDate(settings, scheduledDt.toLocalDate()).first
            val cancelled = db.isPurchaseCancelled(mealDate)
            val alreadyBought = db.hasActivePurchase(mealDate)

            if (eligible && !cancelled && !alreadyBought) {
                when (action) {
                    ACTION_REMINDER -> {
                        val remainingSec = Duration.between(LocalDateTime.now(), scheduledDt).seconds
                        if (remainingSec > 0 && settings.notificationsEnabled && settings.advanceNotificationsEnabled) {
                            NotificationHelper(context, db).showAdvanceReminder(
                                scheduledDt = scheduledDt,
                                mealType = settings.mealType,
                                mealDate = mealDate,
                                leadMinutes = leadMinutes,
                                remainingSeconds = remainingSec,
                            )
                        }
                    }

                    ACTION_EXECUTE -> {
                        enqueuePurchaseWork(
                            context = context,
                            triggerSource = "scheduled",
                            modeOverride = null,
                            mealDate = mealDate,
                            singleRunConfirmAuto = false,
                        )
                    }
                }
            }
        }

        // Always advance cleanly to the next reminder or next day's execution alarm.
        val after = LocalDateTime.now().plusSeconds(2)
        scheduler.scheduleNext(settings, after)
    }

    companion object {
        const val ACTION_REMINDER = "com.ruet.mealtoken.ACTION_REMINDER"
        const val ACTION_EXECUTE = "com.ruet.mealtoken.ACTION_EXECUTE"

        fun enqueuePurchaseWork(
            context: Context,
            triggerSource: String,
            modeOverride: String?,
            mealDate: String?,
            singleRunConfirmAuto: Boolean,
        ) {
            val constraints = Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
            val req = OneTimeWorkRequestBuilder<PurchaseWorker>()
                .setConstraints(constraints)
                .setInputData(
                    workDataOf(
                        PurchaseWorker.KEY_TRIGGER_SOURCE to triggerSource,
                        PurchaseWorker.KEY_MODE_OVERRIDE to modeOverride,
                        PurchaseWorker.KEY_MEAL_DATE to mealDate,
                        PurchaseWorker.KEY_SINGLE_RUN_CONFIRM to singleRunConfirmAuto,
                    )
                )
                .build()
            val uniqueName = if (modeOverride == "dry_run") {
                "ruet_meal_dry_run"
            } else {
                "ruet_meal_purchase_${mealDate ?: "current"}"
            }
            WorkManager.getInstance(context).enqueueUniqueWork(
                uniqueName,
                ExistingWorkPolicy.KEEP,
                req,
            )
        }
    }
}
