package com.ruet.mealtoken.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.ruet.mealtoken.bg.AlarmScheduler
import com.ruet.mealtoken.bg.NotificationHelper
import com.ruet.mealtoken.bg.PlannedAlarm
import com.ruet.mealtoken.bg.computeNextAlarm
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.AppEventRecord
import com.ruet.mealtoken.data.AppSettings
import com.ruet.mealtoken.data.ExecutionRecord
import com.ruet.mealtoken.data.NotificationRecord
import com.ruet.mealtoken.data.PersistentCookieJar
import com.ruet.mealtoken.data.PurchaseRecord
import com.ruet.mealtoken.data.SecureCredentialStore
import com.ruet.mealtoken.data.SettingsRepository
import com.ruet.mealtoken.data.computeTargetMealDate
import com.ruet.mealtoken.portal.RuetPortalClient
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import java.time.LocalDateTime

data class UiState(
    val settings: AppSettings = AppSettings(),
    val passwordStored: Boolean = false,
    val upcomingMealDate: String = computeTargetMealDate().toString(),
    val upcomingPurchased: Boolean = false,
    val upcomingCancelled: Boolean = false,
    val nextAlarm: PlannedAlarm? = null,
    val canScheduleExact: Boolean = true,
    val lastExecution: ExecutionRecord? = null,
    val purchases: List<PurchaseRecord> = emptyList(),
    val executions: List<ExecutionRecord> = emptyList(),
    val notifications: List<NotificationRecord> = emptyList(),
    val events: List<AppEventRecord> = emptyList(),
    val busy: Boolean = false,
    val refreshing: Boolean = false,
    val statusBanner: String? = null,
)

class DashboardViewModel(application: Application) : AndroidViewModel(application) {
    private val settingsRepo = SettingsRepository(application)
    private val db = AppDatabaseHelper(application)
    private val secureStore = SecureCredentialStore(application)
    private val cookieJar = PersistentCookieJar(secureStore)
    private val notifier = NotificationHelper(application, db)
    private val scheduler = AlarmScheduler(application)

    private val _state = MutableStateFlow(UiState())
    val state: StateFlow<UiState> = _state.asStateFlow()

    init {
        refresh()
    }

    fun refresh(banner: String? = _state.value.statusBanner) {
        viewModelScope.launch(Dispatchers.IO) {
            loadLocalSnapshot(banner = banner, refreshing = false)
        }
    }

    /**
     * Triggered by pull-to-refresh: reloads local SQLite/alarms and quietly syncs
     * read-only transaction history from the portal so external purchases reflect immediately.
     */
    fun pullRefresh() {
        if (_state.value.refreshing || _state.value.busy) return
        _state.value = _state.value.copy(refreshing = true)
        viewModelScope.launch(Dispatchers.IO) {
            var banner: String? = "Synced!"
            val s = settingsRepo.load()
            if (s.username.isNotBlank()) {
                try {
                    val client = RuetPortalClient(
                        cookieJar = cookieJar,
                        store = db,
                        credentials = secureStore,
                        notifier = null,
                    )
                    client.syncPortalStatusReadOnly(s)
                    scheduler.scheduleNext(s, db = db)
                    banner = "Synced with RUET portal."
                } catch (_: Exception) {
                    banner = "Refreshed locally (portal unreachable)."
                }
            }
            loadLocalSnapshot(banner = banner, refreshing = false)
        }
    }

    private fun loadLocalSnapshot(banner: String?, refreshing: Boolean) {
        val s = settingsRepo.load()
        val upcoming = computeTargetMealDate().toString()
        val purchased = db.hasActivePurchase(upcoming)
        val cancelled = db.isPurchaseCancelled(upcoming)
        val next = computeNextAlarm(s) { mealDate ->
            db.hasActivePurchase(mealDate) || db.isPurchaseCancelled(mealDate)
        }
        val hasPw = s.username.isNotBlank() && secureStore.hasPassword(s.username)
        _state.value = UiState(
            settings = s,
            passwordStored = hasPw,
            upcomingMealDate = upcoming,
            upcomingPurchased = purchased,
            upcomingCancelled = cancelled,
            nextAlarm = next,
            canScheduleExact = scheduler.canScheduleExact(),
            lastExecution = db.getLastExecution(),
            purchases = db.getPurchaseHistory(80),
            executions = db.getRecentExecutions(80),
            notifications = db.getNotificationHistory(100),
            events = db.getEvents(120),
            busy = false,
            refreshing = refreshing,
            statusBanner = banner,
        )
    }

    fun saveSettings(updated: AppSettings, onSuccess: ((String) -> Unit)? = null) {
        val err = updated.validate()
        if (err != null) {
            _state.value = _state.value.copy(statusBanner = "Error: $err")
            return
        }
        viewModelScope.launch(Dispatchers.IO) {
            settingsRepo.save(updated)
            val scheduled = if (updated.scheduleEnabled) {
                scheduler.scheduleNext(updated, db = db)
            } else {
                scheduler.cancelAll()
                null
            }
            val msg = if (updated.scheduleEnabled && scheduled != null) {
                "Settings saved! Next alarm: ${scheduled.triggerAt.toLocalDate()} ${"%02d:%02d".format(scheduled.triggerAt.hour, scheduled.triggerAt.minute)} (${scheduled.friendlyLabel()})"
            } else if (!updated.scheduleEnabled) {
                "Settings saved! Daily schedule is paused."
            } else {
                "Settings saved!"
            }
            refresh(msg)
            if (onSuccess != null) {
                kotlinx.coroutines.withContext(Dispatchers.Main) {
                    onSuccess(msg)
                }
            }
        }
    }

    fun saveCredentials(username: String, password: String) {
        val cleanUser = username.trim()
        if (cleanUser.isEmpty() || password.isEmpty()) {
            _state.value = _state.value.copy(statusBanner = "Enter both RUET email and password.")
            return
        }
        viewModelScope.launch(Dispatchers.IO) {
            secureStore.savePassword(cleanUser, password)
            val updated = settingsRepo.load().copy(username = cleanUser)
            settingsRepo.save(updated)
            refresh("Password saved securely in Android Keystore for $cleanUser.")
        }
    }

    fun deletePassword() {
        val user = settingsRepo.load().username.trim()
        if (user.isEmpty()) return
        viewModelScope.launch(Dispatchers.IO) {
            secureStore.deletePassword(user)
            refresh("Removed saved password for $user.")
        }
    }

    fun clearSession() {
        viewModelScope.launch(Dispatchers.IO) {
            cookieJar.clear()
            refresh("Cleared saved portal session cookies.")
        }
    }

    fun toggleCancelUpcoming() {
        viewModelScope.launch(Dispatchers.IO) {
            val mealDate = computeTargetMealDate().toString()
            if (db.hasActivePurchase(mealDate)) {
                refresh("Meal token for $mealDate is already purchased.")
                return@launch
            }
            val s = settingsRepo.load()
            if (db.isPurchaseCancelled(mealDate)) {
                db.clearUpcomingCancellation(mealDate)
                scheduler.scheduleNext(s, db = db)
                db.logEvent("INFO", "ui", "resumed", "Cleared cancellation for $mealDate.")
                refresh("Upcoming purchase for $mealDate is active again.")
            } else {
                db.cancelUpcomingPurchase(mealDate, "Cancelled from Android app.")
                scheduler.scheduleNext(s, db = db)
                db.logEvent("INFO", "ui", "cancelled", "Cancelled upcoming purchase for $mealDate.")
                refresh("Cancelled upcoming purchase for $mealDate.")
            }
        }
    }

    fun toggleSchedule() {
        val current = settingsRepo.load()
        val updated = current.copy(scheduleEnabled = !current.scheduleEnabled)
        saveSettings(updated)
    }

    fun sendTestReminder() {
        viewModelScope.launch(Dispatchers.IO) {
            val s = settingsRepo.load()
            val targetDt = LocalDateTime.now().plusMinutes(s.reminderMinutesBefore.toLong())
            val mealDate = computeTargetMealDate(targetDt.toLocalDate()).toString()
            val sent = notifier.showAdvanceReminder(
                scheduledDt = targetDt,
                mealType = s.mealType,
                mealDate = mealDate,
                leadMinutes = s.reminderMinutesBefore,
                remainingSeconds = s.reminderMinutesBefore * 60L,
            )
            refresh(
                if (sent) "Test reminder sent (check your notification shade for Buy Now / Cancel / Pause)."
                else "Could not show notification — grant Notification permission first.",
            )
        }
    }

    fun runNow(dryRun: Boolean) {
        if (_state.value.busy) return
        _state.value = _state.value.copy(
            busy = true,
            statusBanner = if (dryRun) "Running safe dry-run..." else "Running meal token purchase...",
        )
        viewModelScope.launch(Dispatchers.IO) {
            val s = settingsRepo.load()
            val client = RuetPortalClient(
                cookieJar = cookieJar,
                store = db,
                credentials = secureStore,
                notifier = if (s.notificationsEnabled) notifier else null,
            )
            val res = client.runPurchaseFlow(
                settings = s,
                modeOverride = if (dryRun) "dry_run" else "auto",
                triggerSource = if (dryRun) "dry_run" else "manual_buy_now",
                singleRunConfirmAuto = !dryRun,
            )
            scheduler.scheduleNext(s, db = db)
            refresh("[${res.status.uppercase()}] ${res.message}")
        }
    }
}
