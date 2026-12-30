package com.ruet.mealtoken.bg

import android.content.Context
import androidx.work.CoroutineWorker
import androidx.work.WorkerParameters
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.PersistentCookieJar
import com.ruet.mealtoken.data.SecureCredentialStore
import com.ruet.mealtoken.data.SettingsRepository
import com.ruet.mealtoken.portal.RuetPortalClient
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.time.LocalDate

class PurchaseWorker(
    appContext: Context,
    workerParams: WorkerParameters,
) : CoroutineWorker(appContext, workerParams) {

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val settingsRepo = SettingsRepository(applicationContext)
        val settings = settingsRepo.load()
        val db = AppDatabaseHelper(applicationContext)
        val secureStore = SecureCredentialStore(applicationContext)
        val cookieJar = PersistentCookieJar(secureStore)
        val notifier = NotificationHelper(applicationContext, db)

        val triggerSource = inputData.getString(KEY_TRIGGER_SOURCE) ?: "manual"
        val modeOverride = inputData.getString(KEY_MODE_OVERRIDE)
        val mealDateRaw = inputData.getString(KEY_MEAL_DATE)
        val singleRunConfirm = inputData.getBoolean(KEY_SINGLE_RUN_CONFIRM, false)
        val targetDate = mealDateRaw?.let {
            try {
                LocalDate.parse(it)
            } catch (_: Exception) {
                null
            }
        }

        val client = RuetPortalClient(
            cookieJar = cookieJar,
            store = db,
            credentials = secureStore,
            notifier = if (settings.notificationsEnabled) notifier else null,
        )

        val res = client.runPurchaseFlow(
            settings = settings,
            modeOverride = modeOverride,
            triggerSource = triggerSource,
            targetDateOverride = targetDate,
            singleRunConfirmAuto = singleRunConfirm,
        )

        AlarmScheduler(applicationContext).scheduleNext(settings, db = db)

        if (res.status in setOf("success", "dry_run_ok", "skipped_duplicate", "skipped_holiday", "skipped_schedule", "cancelled", "awaiting_confirmation")) {
            Result.success()
        } else {
            Result.failure()
        }
    }

    companion object {
        const val KEY_TRIGGER_SOURCE = "trigger_source"
        const val KEY_MODE_OVERRIDE = "mode_override"
        const val KEY_MEAL_DATE = "meal_date"
        const val KEY_SINGLE_RUN_CONFIRM = "single_run_confirm"
    }
}
