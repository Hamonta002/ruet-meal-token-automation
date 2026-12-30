package com.ruet.mealtoken.data

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteConstraintException
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import java.security.MessageDigest
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter

data class ExecutionRecord(
    val id: Long,
    val startedAt: String,
    val finishedAt: String?,
    val triggerSource: String,
    val mode: String,
    val mealDate: String?,
    val mealType: String?,
    val status: String,
    val price: Double?,
    val balanceBefore: Double?,
    val balanceAfter: Double?,
    val attempts: Int,
    val message: String,
)

data class PurchaseRecord(
    val id: Long,
    val mealDate: String,
    val mealType: String,
    val price: Double?,
    val status: String,
    val source: String,
    val portalReference: String?,
    val balanceAfter: Double?,
    val note: String?,
    val createdAt: String,
)

data class NotificationRecord(
    val id: Long,
    val createdAt: String,
    val eventType: String,
    val mealDate: String?,
    val scheduledFor: String?,
    val title: String,
    val message: String,
    val delivered: Boolean,
)

data class PortalTxRow(
    val txDate: String,
    val txType: String,
    val method: String,
    val amount: Double?,
    val status: String,
    val balanceAfter: Double?,
    val note: String,
    val extractedMealDate: String?,
)

data class AppEventRecord(
    val id: Long,
    val createdAt: String,
    val level: String,
    val module: String,
    val eventType: String,
    val message: String,
)

class DuplicatePurchaseException(message: String) : RuntimeException(message)

interface MealTokenStore {
    fun startExecution(triggerSource: String, mode: String, mealDate: String?, mealType: String?): Long
    fun finishExecution(
        executionId: Long,
        status: String,
        message: String,
        price: Double? = null,
        balanceBefore: Double? = null,
        balanceAfter: Double? = null,
        attempts: Int = 1,
        mealDate: String? = null,
    )
    fun hasActivePurchase(mealDate: String): Boolean
    fun reservePurchase(mealDate: String, mealType: String, price: Double?, source: String, executionId: Long?, note: String?): Long
    fun recordAwaitingConfirmation(mealDate: String, mealType: String, price: Double?, executionId: Long?, note: String?): Long
    fun markPurchaseCompleted(purchaseId: Long, portalReference: String?, balanceAfter: Double?, note: String?, price: Double?)
    fun markPurchaseFailed(purchaseId: Long, status: String, note: String?)
    fun recordExternalPurchase(mealDate: String, mealType: String, price: Double?, portalReference: String?, balanceAfter: Double?, note: String?): Long?
    fun upsertPortalTransactions(transactions: List<PortalTxRow>): Int
    fun hasPortalMealDeduction(mealDate: String): Boolean
    fun tryClaimNotification(
        eventType: String,
        title: String,
        message: String,
        dedupeKey: String?,
        mealDate: String?,
        scheduledFor: String?,
    ): Long?
    fun updateNotificationDelivered(notificationId: Long, delivered: Boolean)
    fun cancelUpcomingPurchase(mealDate: String, reason: String)
    fun clearUpcomingCancellation(mealDate: String)
    fun isPurchaseCancelled(mealDate: String): Boolean
    fun logEvent(level: String, module: String, eventType: String, message: String)
    fun getPurchaseHistory(limit: Int = 100): List<PurchaseRecord>
    fun getRecentExecutions(limit: Int = 100): List<ExecutionRecord>
    fun getLastExecution(): ExecutionRecord?
    fun getNotificationHistory(limit: Int = 100): List<NotificationRecord>
    fun getEvents(limit: Int = 150): List<AppEventRecord>
}

fun portalTxFingerprint(tx: PortalTxRow): String {
    val amt = tx.amount?.let { "%.2f".format(it) } ?: ""
    val bal = tx.balanceAfter?.let { "%.2f".format(it) } ?: ""
    val raw = listOf(
        tx.txDate.trim(),
        tx.txType.trim().lowercase(),
        tx.method.trim().lowercase(),
        amt,
        tx.status.trim().lowercase(),
        bal,
        tx.note.trim(),
    ).joinToString("|")
    val digest = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(Charsets.UTF_8))
    return digest.joinToString("") { "%02x".format(it) }
}

private fun nowIso(): String = ZonedDateTime.now().format(DateTimeFormatter.ISO_OFFSET_DATE_TIME).take(25)

/**
 * WAL-mode SQLite persistence matching the Python/desktop schema cleanly without KSP/Room coupling.
 */
class AppDatabaseHelper(context: Context) :
    SQLiteOpenHelper(context.applicationContext, DB_NAME, null, DB_VERSION),
    MealTokenStore {

    override fun onConfigure(db: SQLiteDatabase) {
        super.onConfigure(db)
        db.enableWriteAheadLogging()
        db.setForeignKeyConstraintsEnabled(true)
    }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS executions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                trigger_source TEXT NOT NULL,
                mode TEXT NOT NULL,
                meal_date TEXT,
                meal_type TEXT,
                status TEXT NOT NULL,
                price REAL,
                wallet_balance_before REAL,
                wallet_balance_after REAL,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                message TEXT
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                meal_date TEXT NOT NULL,
                meal_type TEXT NOT NULL,
                price REAL,
                status TEXT NOT NULL,
                source TEXT NOT NULL,
                portal_reference TEXT,
                execution_id INTEGER,
                wallet_balance_after REAL,
                raw_note TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (execution_id) REFERENCES executions(id) ON DELETE SET NULL
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_active_date
            ON purchases(meal_date)
            WHERE status IN ('reserved', 'completed')
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS portal_transactions (
                fingerprint TEXT PRIMARY KEY,
                tx_date TEXT,
                tx_type TEXT,
                method TEXT,
                amount REAL,
                status TEXT,
                balance_after REAL,
                note TEXT,
                extracted_meal_date TEXT,
                seen_at TEXT NOT NULL
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                dedupe_key TEXT,
                meal_date TEXT,
                scheduled_for TEXT,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                delivered INTEGER NOT NULL DEFAULT 0
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe
            ON notifications(dedupe_key)
            WHERE dedupe_key IS NOT NULL
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS scheduled_overrides (
                meal_date TEXT PRIMARY KEY,
                action TEXT NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL
            )
            """.trimIndent()
        )
        db.execSQL(
            """
            CREATE TABLE IF NOT EXISTS app_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                level TEXT NOT NULL,
                module TEXT NOT NULL,
                event_type TEXT NOT NULL,
                message TEXT NOT NULL
            )
            """.trimIndent()
        )
    }

    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) {
        onCreate(db)
    }

    override fun startExecution(triggerSource: String, mode: String, mealDate: String?, mealType: String?): Long {
        val cv = ContentValues().apply {
            put("started_at", nowIso())
            put("trigger_source", triggerSource)
            put("mode", mode)
            put("meal_date", mealDate)
            put("meal_type", mealType)
            put("status", "running")
            put("message", "Execution started.")
        }
        return writableDatabase.insertOrThrow("executions", null, cv)
    }

    override fun finishExecution(
        executionId: Long,
        status: String,
        message: String,
        price: Double?,
        balanceBefore: Double?,
        balanceAfter: Double?,
        attempts: Int,
        mealDate: String?,
    ) {
        val cv = ContentValues().apply {
            put("finished_at", nowIso())
            put("status", status)
            put("message", message)
            if (price != null) put("price", price)
            if (balanceBefore != null) put("wallet_balance_before", balanceBefore)
            if (balanceAfter != null) put("wallet_balance_after", balanceAfter)
            put("attempt_count", attempts)
            if (mealDate != null) put("meal_date", mealDate)
        }
        writableDatabase.update("executions", cv, "id = ?", arrayOf(executionId.toString()))
    }

    override fun hasActivePurchase(mealDate: String): Boolean {
        readableDatabase.rawQuery(
            "SELECT 1 FROM purchases WHERE meal_date = ? AND status IN ('reserved', 'completed') LIMIT 1",
            arrayOf(mealDate),
        ).use { return it.moveToFirst() }
    }

    override fun reservePurchase(
        mealDate: String,
        mealType: String,
        price: Double?,
        source: String,
        executionId: Long?,
        note: String?,
    ): Long {
        val db = writableDatabase
        val now = nowIso()
        db.beginTransactionNonExclusive()
        try {
            val cv = ContentValues().apply {
                put("meal_date", mealDate)
                put("meal_type", mealType)
                if (price != null) put("price", price)
                put("status", "reserved")
                put("source", source)
                if (executionId != null) put("execution_id", executionId)
                put("raw_note", note)
                put("created_at", now)
                put("updated_at", now)
            }
            val id = db.insertOrThrow("purchases", null, cv)
            db.setTransactionSuccessful()
            return id
        } catch (exc: SQLiteConstraintException) {
            throw DuplicatePurchaseException("Duplicate prevented: active meal token already exists for $mealDate.")
        } finally {
            db.endTransaction()
        }
    }

    override fun recordAwaitingConfirmation(
        mealDate: String,
        mealType: String,
        price: Double?,
        executionId: Long?,
        note: String?,
    ): Long {
        val now = nowIso()
        val cv = ContentValues().apply {
            put("meal_date", mealDate)
            put("meal_type", mealType)
            if (price != null) put("price", price)
            put("status", "awaiting_confirmation")
            put("source", "android_semi_auto")
            if (executionId != null) put("execution_id", executionId)
            put("raw_note", note)
            put("created_at", now)
            put("updated_at", now)
        }
        return writableDatabase.insertOrThrow("purchases", null, cv)
    }

    override fun markPurchaseCompleted(
        purchaseId: Long,
        portalReference: String?,
        balanceAfter: Double?,
        note: String?,
        price: Double?,
    ) {
        val cv = ContentValues().apply {
            put("status", "completed")
            if (portalReference != null) put("portal_reference", portalReference)
            if (balanceAfter != null) put("wallet_balance_after", balanceAfter)
            if (note != null) put("raw_note", note)
            if (price != null) put("price", price)
            put("updated_at", nowIso())
        }
        writableDatabase.update("purchases", cv, "id = ?", arrayOf(purchaseId.toString()))
    }

    override fun markPurchaseFailed(purchaseId: Long, status: String, note: String?) {
        val cv = ContentValues().apply {
            put("status", status)
            if (note != null) put("raw_note", note)
            put("updated_at", nowIso())
        }
        writableDatabase.update("purchases", cv, "id = ?", arrayOf(purchaseId.toString()))
    }

    override fun recordExternalPurchase(
        mealDate: String,
        mealType: String,
        price: Double?,
        portalReference: String?,
        balanceAfter: Double?,
        note: String?,
    ): Long? {
        val db = writableDatabase
        val now = nowIso()
        db.beginTransactionNonExclusive()
        try {
            db.rawQuery(
                "SELECT id FROM purchases WHERE meal_date = ? AND status IN ('reserved', 'completed') LIMIT 1",
                arrayOf(mealDate),
            ).use {
                if (it.moveToFirst()) {
                    val existingId = it.getLong(0)
                    db.setTransactionSuccessful()
                    return existingId
                }
            }
            val cv = ContentValues().apply {
                put("meal_date", mealDate)
                put("meal_type", mealType)
                if (price != null) put("price", price)
                put("status", "completed")
                put("source", "portal_sync")
                put("portal_reference", portalReference)
                if (balanceAfter != null) put("wallet_balance_after", balanceAfter)
                put("raw_note", note)
                put("created_at", now)
                put("updated_at", now)
            }
            val id = db.insert("purchases", null, cv)
            db.setTransactionSuccessful()
            return if (id >= 0) id else null
        } finally {
            db.endTransaction()
        }
    }

    override fun upsertPortalTransactions(transactions: List<PortalTxRow>): Int {
        val db = writableDatabase
        val now = nowIso()
        var inserted = 0
        db.beginTransactionNonExclusive()
        try {
            for (tx in transactions) {
                val cv = ContentValues().apply {
                    put("fingerprint", portalTxFingerprint(tx))
                    put("tx_date", tx.txDate)
                    put("tx_type", tx.txType)
                    put("method", tx.method)
                    if (tx.amount != null) put("amount", tx.amount)
                    put("status", tx.status)
                    if (tx.balanceAfter != null) put("balance_after", tx.balanceAfter)
                    put("note", tx.note)
                    put("extracted_meal_date", tx.extractedMealDate)
                    put("seen_at", now)
                }
                val rowId = db.insertWithOnConflict(
                    "portal_transactions",
                    null,
                    cv,
                    SQLiteDatabase.CONFLICT_IGNORE,
                )
                if (rowId >= 0) inserted++
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
        return inserted
    }

    override fun hasPortalMealDeduction(mealDate: String): Boolean {
        readableDatabase.rawQuery(
            """
            SELECT 1 FROM portal_transactions
            WHERE extracted_meal_date = ?
              AND LOWER(COALESCE(tx_type, '')) LIKE '%deduction%'
              AND LOWER(COALESCE(status, '')) IN ('completed', 'approved', 'success', 'paid')
            LIMIT 1
            """.trimIndent(),
            arrayOf(mealDate),
        ).use { return it.moveToFirst() }
    }

    override fun tryClaimNotification(
        eventType: String,
        title: String,
        message: String,
        dedupeKey: String?,
        mealDate: String?,
        scheduledFor: String?,
    ): Long? {
        val cv = ContentValues().apply {
            put("created_at", nowIso())
            put("event_type", eventType)
            put("dedupe_key", dedupeKey)
            put("meal_date", mealDate)
            put("scheduled_for", scheduledFor)
            put("title", title)
            put("message", message)
            put("delivered", 0)
        }
        val id = writableDatabase.insertWithOnConflict(
            "notifications",
            null,
            cv,
            SQLiteDatabase.CONFLICT_IGNORE,
        )
        return if (id >= 0) id else null
    }

    override fun updateNotificationDelivered(notificationId: Long, delivered: Boolean) {
        val cv = ContentValues().apply { put("delivered", if (delivered) 1 else 0) }
        writableDatabase.update("notifications", cv, "id = ?", arrayOf(notificationId.toString()))
    }

    override fun cancelUpcomingPurchase(mealDate: String, reason: String) {
        val cv = ContentValues().apply {
            put("meal_date", mealDate)
            put("action", "cancelled")
            put("reason", reason)
            put("created_at", nowIso())
        }
        writableDatabase.insertWithOnConflict(
            "scheduled_overrides",
            null,
            cv,
            SQLiteDatabase.CONFLICT_REPLACE,
        )
    }

    override fun clearUpcomingCancellation(mealDate: String) {
        writableDatabase.delete("scheduled_overrides", "meal_date = ?", arrayOf(mealDate))
    }

    override fun isPurchaseCancelled(mealDate: String): Boolean {
        readableDatabase.rawQuery(
            "SELECT action FROM scheduled_overrides WHERE meal_date = ? LIMIT 1",
            arrayOf(mealDate),
        ).use {
            return it.moveToFirst() && it.getString(0) == "cancelled"
        }
    }

    override fun logEvent(level: String, module: String, eventType: String, message: String) {
        val cv = ContentValues().apply {
            put("created_at", nowIso())
            put("level", level.uppercase())
            put("module", module)
            put("event_type", eventType)
            put("message", message.take(500))
        }
        writableDatabase.insert("app_events", null, cv)
    }

    override fun getPurchaseHistory(limit: Int): List<PurchaseRecord> {
        val out = mutableListOf<PurchaseRecord>()
        readableDatabase.rawQuery(
            "SELECT id, meal_date, meal_type, price, status, source, portal_reference, wallet_balance_after, raw_note, created_at FROM purchases ORDER BY meal_date DESC, id DESC LIMIT ?",
            arrayOf(limit.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    PurchaseRecord(
                        id = c.getLong(0),
                        mealDate = c.getString(1),
                        mealType = c.getString(2),
                        price = if (c.isNull(3)) null else c.getDouble(3),
                        status = c.getString(4),
                        source = c.getString(5),
                        portalReference = c.getString(6),
                        balanceAfter = if (c.isNull(7)) null else c.getDouble(7),
                        note = c.getString(8),
                        createdAt = c.getString(9),
                    )
                )
            }
        }
        return out
    }

    override fun getRecentExecutions(limit: Int): List<ExecutionRecord> {
        val out = mutableListOf<ExecutionRecord>()
        readableDatabase.rawQuery(
            "SELECT id, started_at, finished_at, trigger_source, mode, meal_date, meal_type, status, price, wallet_balance_before, wallet_balance_after, attempt_count, message FROM executions ORDER BY id DESC LIMIT ?",
            arrayOf(limit.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    ExecutionRecord(
                        id = c.getLong(0),
                        startedAt = c.getString(1),
                        finishedAt = c.getString(2),
                        triggerSource = c.getString(3),
                        mode = c.getString(4),
                        mealDate = c.getString(5),
                        mealType = c.getString(6),
                        status = c.getString(7),
                        price = if (c.isNull(8)) null else c.getDouble(8),
                        balanceBefore = if (c.isNull(9)) null else c.getDouble(9),
                        balanceAfter = if (c.isNull(10)) null else c.getDouble(10),
                        attempts = c.getInt(11),
                        message = c.getString(12) ?: "",
                    )
                )
            }
        }
        return out
    }

    override fun getLastExecution(): ExecutionRecord? = getRecentExecutions(1).firstOrNull()

    override fun getNotificationHistory(limit: Int): List<NotificationRecord> {
        val out = mutableListOf<NotificationRecord>()
        readableDatabase.rawQuery(
            "SELECT id, created_at, event_type, meal_date, scheduled_for, title, message, delivered FROM notifications ORDER BY id DESC LIMIT ?",
            arrayOf(limit.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    NotificationRecord(
                        id = c.getLong(0),
                        createdAt = c.getString(1),
                        eventType = c.getString(2),
                        mealDate = c.getString(3),
                        scheduledFor = c.getString(4),
                        title = c.getString(5),
                        message = c.getString(6),
                        delivered = c.getInt(7) == 1,
                    )
                )
            }
        }
        return out
    }

    override fun getEvents(limit: Int): List<AppEventRecord> {
        val out = mutableListOf<AppEventRecord>()
        readableDatabase.rawQuery(
            "SELECT id, created_at, level, module, event_type, message FROM app_events ORDER BY id DESC LIMIT ?",
            arrayOf(limit.toString()),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(
                    AppEventRecord(
                        id = c.getLong(0),
                        createdAt = c.getString(1),
                        level = c.getString(2),
                        module = c.getString(3),
                        eventType = c.getString(4),
                        message = c.getString(5),
                    )
                )
            }
        }
        return out
    }

    companion object {
        const val DB_NAME = "ruet_meal_tokens.db"
        const val DB_VERSION = 1
    }
}
