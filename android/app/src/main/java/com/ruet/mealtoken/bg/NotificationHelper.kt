package com.ruet.mealtoken.bg

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import androidx.core.app.ActivityCompat
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.ruet.mealtoken.MainActivity
import com.ruet.mealtoken.R
import com.ruet.mealtoken.data.AppDatabaseHelper
import com.ruet.mealtoken.data.PortalDefaults
import com.ruet.mealtoken.portal.PortalNotifier
import java.time.LocalDateTime
import java.time.format.DateTimeFormatter
import kotlin.math.max
import kotlin.math.roundToInt

class NotificationHelper(
    private val context: Context,
    private val db: AppDatabaseHelper = AppDatabaseHelper(context),
) : PortalNotifier {

    fun ensureChannels() {
        val mgr = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val reminderChannel = NotificationChannel(
            CHANNEL_REMINDERS,
            "Advance Meal Reminders",
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = "Alerts before your scheduled RUET meal token purchase with Buy Now, Cancel, and Pause actions."
            enableVibration(true)
        }
        val resultChannel = NotificationChannel(
            CHANNEL_RESULTS,
            "Purchase Results & Alerts",
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = "Purchase confirmations, duplicate alerts, low balance, and error notices."
            enableVibration(true)
        }
        mgr.createNotificationChannel(reminderChannel)
        mgr.createNotificationChannel(resultChannel)
    }

    private fun canPost(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ActivityCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) ==
                PackageManager.PERMISSION_GRANTED
        } else {
            NotificationManagerCompat.from(context).areNotificationsEnabled()
        }
    }

    private fun openAppIntent(): PendingIntent {
        val intent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        return PendingIntent.getActivity(
            context,
            0,
            intent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
    }

    override fun notify(
        eventType: String,
        title: String?,
        message: String,
        dedupeKey: String?,
        mealDate: String?,
        scheduledFor: String?,
    ): Boolean {
        ensureChannels()
        val resolvedTitle = (title ?: defaultTitle(eventType)).trim().take(80)
        val resolvedMessage = message.replace(Regex("\\s+"), " ").trim().take(400)
        val notifId = db.tryClaimNotification(
            eventType = eventType,
            title = resolvedTitle,
            message = resolvedMessage,
            dedupeKey = dedupeKey,
            mealDate = mealDate,
            scheduledFor = scheduledFor,
        ) ?: return false

        if (!canPost()) {
            db.updateNotificationDelivered(notifId, false)
            return false
        }

        val notification = NotificationCompat.Builder(context, CHANNEL_RESULTS)
            .setSmallIcon(R.drawable.ic_stat_meal)
            .setContentTitle(resolvedTitle)
            .setContentText(resolvedMessage)
            .setStyle(NotificationCompat.BigTextStyle().bigText(resolvedMessage))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(openAppIntent())
            .build()

        return try {
            NotificationManagerCompat.from(context).notify((notifId % Int.MAX_VALUE).toInt(), notification)
            db.updateNotificationDelivered(notifId, true)
            true
        } catch (_: SecurityException) {
            db.updateNotificationDelivered(notifId, false)
            false
        }
    }

    fun showAdvanceReminder(
        scheduledDt: LocalDateTime,
        mealType: String,
        mealDate: String,
        leadMinutes: Int,
        remainingSeconds: Long,
    ): Boolean {
        ensureChannels()
        val schedTime = scheduledDt.format(TIME_FMT)
        val schedFor = scheduledDt.format(DATETIME_FMT)
        val mealLabel = PortalDefaults.MEAL_LABELS[mealType] ?: mealType
        val remText = formatRemaining(remainingSeconds)
        val dedupeKey = "android_rem:${scheduledDt.toLocalDate()}:$schedTime:$mealDate:${leadMinutes}m"
        val title = "Meal Purchase in $remText"
        val body = "Time: $schedTime | Meal: $mealLabel | Date: $mealDate | Remaining: $remText"

        val notifId = db.tryClaimNotification(
            eventType = "reminder_${leadMinutes}m",
            title = title,
            message = body,
            dedupeKey = dedupeKey,
            mealDate = mealDate,
            scheduledFor = schedFor,
        ) ?: return false

        if (!canPost()) {
            db.updateNotificationDelivered(notifId, false)
            return false
        }

        val androidNotifId = REMINDER_NOTIFICATION_ID
        val buyNowIntent = actionPendingIntent(
            requestCode = 2001,
            action = ReminderActionReceiver.ACTION_BUY_NOW,
            mealDate = mealDate,
            mealType = mealType,
            notifId = androidNotifId,
        )
        val cancelIntent = actionPendingIntent(
            requestCode = 2002,
            action = ReminderActionReceiver.ACTION_CANCEL,
            mealDate = mealDate,
            mealType = mealType,
            notifId = androidNotifId,
        )
        val pauseIntent = actionPendingIntent(
            requestCode = 2003,
            action = ReminderActionReceiver.ACTION_PAUSE,
            mealDate = mealDate,
            mealType = mealType,
            notifId = androidNotifId,
        )

        val notification = NotificationCompat.Builder(context, CHANNEL_REMINDERS)
            .setSmallIcon(R.drawable.ic_stat_meal)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText("$body\nTap Buy Now, Cancel, or Pause below."))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_REMINDER)
            .setAutoCancel(true)
            .setContentIntent(openAppIntent())
            .addAction(0, "Buy Now", buyNowIntent)
            .addAction(0, "Cancel", cancelIntent)
            .addAction(0, "Pause", pauseIntent)
            .build()

        return try {
            NotificationManagerCompat.from(context).notify(androidNotifId, notification)
            db.updateNotificationDelivered(notifId, true)
            true
        } catch (_: SecurityException) {
            db.updateNotificationDelivered(notifId, false)
            false
        }
    }

    private fun actionPendingIntent(
        requestCode: Int,
        action: String,
        mealDate: String,
        mealType: String,
        notifId: Int,
    ): PendingIntent {
        val intent = Intent(context, ReminderActionReceiver::class.java).apply {
            this.action = action
            putExtra(ReminderActionReceiver.EXTRA_MEAL_DATE, mealDate)
            putExtra(ReminderActionReceiver.EXTRA_MEAL_TYPE, mealType)
            putExtra(ReminderActionReceiver.EXTRA_NOTIFICATION_ID, notifId)
        }
        return PendingIntent.getBroadcast(
            context,
            requestCode,
            intent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
    }

    private fun formatRemaining(remainingSeconds: Long): String {
        val sec = max(0L, remainingSeconds)
        if (sec < 60L) return "$sec sec"
        val mins = (sec / 60.0).roundToInt().coerceAtLeast(1)
        return "$mins min"
    }

    private fun defaultTitle(eventType: String): String = when (eventType) {
        "success" -> "Meal Token Purchased"
        "awaiting_confirmation" -> "Meal Token Ready"
        "unavailable" -> "Meal Token Unavailable"
        "insufficient_balance" -> "Insufficient Wallet Balance"
        "login_failed" -> "Portal Login Failed"
        "website_unavailable" -> "Website Unavailable"
        "payment_failed" -> "Purchase Failed"
        "duplicate" -> "Duplicate Purchase Prevented"
        "cancelled" -> "Upcoming Purchase Cancelled"
        "paused" -> "Schedule Paused"
        else -> "RUET Meal Token"
    }

    companion object {
        const val CHANNEL_REMINDERS = "meal_reminders"
        const val CHANNEL_RESULTS = "meal_results"
        const val REMINDER_NOTIFICATION_ID = 10010
        private val TIME_FMT = DateTimeFormatter.ofPattern("HH:mm")
        private val DATETIME_FMT = DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm")
    }
}
