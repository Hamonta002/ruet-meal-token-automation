"""SQLite persistence for executions, purchases, portal history cache, and app events."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config.settings import DEFAULT_DB_PATH

ACTIVE_PURCHASE_STATUSES: tuple[str, ...] = ("reserved", "completed")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class DuplicatePurchaseError(RuntimeError):
    """Raised when attempting to reserve a meal date that already has an active token."""


class DatabaseManager:
    """Thread- and multi-process-safe SQLite manager using WAL mode."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path) if isinstance(db_path, (Path, str)) and db_path != ":memory:" else db_path
        if isinstance(self.db_path, Path):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._memory_conn: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            self._memory_conn = sqlite3.connect(":memory:", isolation_level=None)
            self._memory_conn.row_factory = sqlite3.Row
            self._memory_conn.execute("PRAGMA foreign_keys = ON;")
        self.init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            yield self._memory_conn
            return
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            yield conn
        finally:
            conn.close()

    def close(self) -> None:
        """Close persistent in-memory connection if used."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    def init_schema(self) -> None:
        """Create tables and indexes idempotently."""
        with self._connect() as conn:
            conn.executescript(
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
                    message TEXT,
                    error_details TEXT,
                    screenshot_path TEXT
                );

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
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_active_date
                    ON purchases(meal_date)
                    WHERE status IN ('reserved', 'completed');

                CREATE INDEX IF NOT EXISTS idx_purchases_date
                    ON purchases(meal_date DESC, created_at DESC);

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
                );

                CREATE INDEX IF NOT EXISTS idx_portal_tx_meal_date
                    ON portal_transactions(extracted_meal_date);

                CREATE TABLE IF NOT EXISTS app_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    module TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    details TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_app_events_created
                    ON app_events(id DESC);

                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    dedupe_key TEXT,
                    meal_date TEXT,
                    scheduled_for TEXT,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    delivered INTEGER NOT NULL DEFAULT 0,
                    user_action TEXT
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_notifications_dedupe
                    ON notifications(dedupe_key)
                    WHERE dedupe_key IS NOT NULL;

                CREATE INDEX IF NOT EXISTS idx_notifications_created
                    ON notifications(id DESC);

                CREATE TABLE IF NOT EXISTS scheduled_overrides (
                    meal_date TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )

    def start_execution(
        self,
        *,
        trigger_source: str,
        mode: str,
        meal_date: str | None = None,
        meal_type: str | None = None,
    ) -> int:
        """Insert a new running execution record and return its ID."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO executions (
                    started_at, trigger_source, mode, meal_date, meal_type, status, message
                ) VALUES (?, ?, ?, ?, ?, 'running', 'Execution started.')
                """,
                (now, trigger_source, mode, meal_date, meal_type),
            )
            return int(cur.lastrowid)

    def finish_execution(
        self,
        execution_id: int,
        *,
        status: str,
        message: str,
        price: float | None = None,
        wallet_balance_before: float | None = None,
        wallet_balance_after: float | None = None,
        attempt_count: int = 1,
        error_details: str | None = None,
        screenshot_path: str | None = None,
        meal_date: str | None = None,
        meal_type: str | None = None,
    ) -> None:
        """Mark an execution complete with outcome metadata."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE executions
                SET finished_at = ?,
                    status = ?,
                    message = ?,
                    price = COALESCE(?, price),
                    wallet_balance_before = COALESCE(?, wallet_balance_before),
                    wallet_balance_after = COALESCE(?, wallet_balance_after),
                    attempt_count = ?,
                    error_details = ?,
                    screenshot_path = ?,
                    meal_date = COALESCE(?, meal_date),
                    meal_type = COALESCE(?, meal_type)
                WHERE id = ?
                """,
                (
                    now,
                    status,
                    message,
                    price,
                    wallet_balance_before,
                    wallet_balance_after,
                    attempt_count,
                    error_details,
                    screenshot_path,
                    meal_date,
                    meal_type,
                    execution_id,
                ),
            )

    def get_active_purchase(self, meal_date: str) -> dict[str, Any] | None:
        """Return active ('reserved' or 'completed') regular purchase for `meal_date` if any."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM purchases
                WHERE meal_date = ? AND status IN ('reserved', 'completed')
                ORDER BY id DESC LIMIT 1
                """,
                (meal_date,),
            ).fetchone()
            return dict(row) if row else None

    def has_active_purchase(self, meal_date: str) -> bool:
        """Return True if a regular token is already reserved or completed for `meal_date`."""
        return self.get_active_purchase(meal_date) is not None

    def reserve_purchase(
        self,
        *,
        meal_date: str,
        meal_type: str,
        price: float | None,
        source: str,
        execution_id: int | None = None,
        raw_note: str | None = None,
    ) -> int:
        """Atomically reserve a regular meal purchase before submission to prevent duplicates."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO purchases (
                        meal_date, meal_type, price, status, source,
                        execution_id, raw_note, created_at, updated_at
                    ) VALUES (?, ?, ?, 'reserved', ?, ?, ?, ?, ?)
                    """,
                    (meal_date, meal_type, price, source, execution_id, raw_note, now, now),
                )
                conn.execute("COMMIT;")
                return int(cur.lastrowid)
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                raise DuplicatePurchaseError(
                    f"Duplicate prevented: an active meal token already exists for {meal_date}."
                ) from exc
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def record_awaiting_confirmation(
        self,
        *,
        meal_date: str,
        meal_type: str,
        price: float | None,
        execution_id: int | None = None,
        raw_note: str | None = None,
    ) -> int:
        """Log a semi-automatic prepared purchase awaiting manual approval (not a lock)."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO purchases (
                    meal_date, meal_type, price, status, source,
                    execution_id, raw_note, created_at, updated_at
                ) VALUES (?, ?, ?, 'awaiting_confirmation', 'local_semi_auto', ?, ?, ?, ?)
                """,
                (meal_date, meal_type, price, execution_id, raw_note, now, now),
            )
            return int(cur.lastrowid)

    def mark_purchase_completed(
        self,
        purchase_id: int,
        *,
        portal_reference: str | None = None,
        wallet_balance_after: float | None = None,
        raw_note: str | None = None,
        price: float | None = None,
    ) -> None:
        """Mark a reserved purchase as verified/completed."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE purchases
                SET status = 'completed',
                    portal_reference = COALESCE(?, portal_reference),
                    wallet_balance_after = COALESCE(?, wallet_balance_after),
                    raw_note = COALESCE(?, raw_note),
                    price = COALESCE(?, price),
                    updated_at = ?
                WHERE id = ?
                """,
                (portal_reference, wallet_balance_after, raw_note, price, now, purchase_id),
            )

    def mark_purchase_failed(
        self,
        purchase_id: int,
        *,
        status: str = "failed",
        raw_note: str | None = None,
    ) -> None:
        """Release a reserved purchase lock after confirmed non-purchase failure or cancellation."""
        if status not in ("failed", "cancelled"):
            raise ValueError("status must be 'failed' or 'cancelled'.")
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE purchases
                SET status = ?,
                    raw_note = COALESCE(?, raw_note),
                    updated_at = ?
                WHERE id = ?
                """,
                (status, raw_note, now, purchase_id),
            )

    def record_external_purchase(
        self,
        *,
        meal_date: str,
        meal_type: str = "unknown",
        price: float | None = None,
        portal_reference: str | None = None,
        wallet_balance_after: float | None = None,
        raw_note: str | None = None,
    ) -> int | None:
        """Record a completed purchase discovered on the portal if none is active locally."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    """
                    SELECT id FROM purchases
                    WHERE meal_date = ? AND status IN ('reserved', 'completed')
                    LIMIT 1
                    """,
                    (meal_date,),
                ).fetchone()
                if existing:
                    conn.execute("COMMIT;")
                    return int(existing["id"])
                cur = conn.execute(
                    """
                    INSERT INTO purchases (
                        meal_date, meal_type, price, status, source,
                        portal_reference, wallet_balance_after, raw_note, created_at, updated_at
                    ) VALUES (?, ?, ?, 'completed', 'portal_sync', ?, ?, ?, ?, ?)
                    """,
                    (
                        meal_date,
                        meal_type,
                        price,
                        portal_reference,
                        wallet_balance_after,
                        raw_note,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT;")
                return int(cur.lastrowid)
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def portal_tx_fingerprint(tx: dict[str, Any]) -> str:
        """Build a deterministic hash for a portal transaction row lacking a native ID."""
        parts = [
            str(tx.get("tx_date", "")).strip(),
            str(tx.get("tx_type", "")).strip().lower(),
            str(tx.get("method", "")).strip().lower(),
            "" if tx.get("amount") is None else f"{float(tx['amount']):.2f}",
            str(tx.get("status", "")).strip().lower(),
            "" if tx.get("balance_after") is None else f"{float(tx['balance_after']):.2f}",
            str(tx.get("note", "")).strip(),
        ]
        digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
        return digest

    def upsert_portal_transactions(self, transactions: list[dict[str, Any]]) -> int:
        """Insert newly seen portal transactions and return how many new rows were stored."""
        now = _utc_now_iso()
        inserted = 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for tx in transactions:
                    fp = tx.get("fingerprint") or self.portal_tx_fingerprint(tx)
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO portal_transactions (
                            fingerprint, tx_date, tx_type, method, amount,
                            status, balance_after, note, extracted_meal_date, seen_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            fp,
                            tx.get("tx_date"),
                            tx.get("tx_type"),
                            tx.get("method"),
                            tx.get("amount"),
                            tx.get("status"),
                            tx.get("balance_after"),
                            tx.get("note"),
                            tx.get("extracted_meal_date"),
                            now,
                        ),
                    )
                    inserted += cur.rowcount
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return inserted

    def has_portal_meal_deduction(self, meal_date: str) -> bool:
        """Return True if cached portal history shows a completed meal deduction for `meal_date`."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM portal_transactions
                WHERE extracted_meal_date = ?
                  AND LOWER(COALESCE(tx_type, '')) LIKE '%deduction%'
                  AND LOWER(COALESCE(status, '')) IN ('completed', 'approved', 'success')
                LIMIT 1
                """,
                (meal_date,),
            ).fetchone()
            return row is not None

    def log_event(
        self,
        level: str,
        module: str,
        event_type: str,
        message: str,
        details: str | None = None,
    ) -> int:
        """Store a structured event/error entry for the desktop dashboard."""
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO app_events (created_at, level, module, event_type, message, details)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (now, level.upper(), module, event_type, message, details),
            )
            return int(cur.lastrowid)

    def get_purchase_history(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch recent purchase rows ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM purchases
                ORDER BY meal_date DESC, id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_executions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch recent automation execution logs."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM executions
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_last_execution(self) -> dict[str, Any] | None:
        """Fetch the most recent execution record, or None."""
        rows = self.get_recent_executions(limit=1)
        return rows[0] if rows else None

    def get_portal_transactions(self, limit: int = 50) -> list[dict[str, Any]]:
        """Fetch cached portal transactions."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM portal_transactions
                ORDER BY seen_at DESC, tx_date DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_error_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Fetch recent WARNING/ERROR events for the dashboard error tab."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM app_events
                WHERE level IN ('WARNING', 'ERROR', 'CRITICAL')
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_events(self, limit: int = 100) -> list[dict[str, Any]]:
        """Fetch recent events of all severity levels."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM app_events
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------- Notifications & Overrides
    def try_claim_notification(
        self,
        *,
        event_type: str,
        title: str,
        message: str,
        dedupe_key: str | None = None,
        meal_date: str | None = None,
        scheduled_for: str | None = None,
    ) -> int | None:
        """Atomically record a notification; return None if `dedupe_key` already exists."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO notifications (
                        created_at, event_type, dedupe_key, meal_date,
                        scheduled_for, title, message, delivered
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (now, event_type, dedupe_key, meal_date, scheduled_for, title, message),
                )
                if cur.rowcount == 0:
                    conn.execute("COMMIT;")
                    return None
                notif_id = int(cur.lastrowid)
                conn.execute("COMMIT;")
                return notif_id
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def update_notification_status(
        self,
        notification_id: int,
        *,
        delivered: bool | None = None,
        user_action: str | None = None,
    ) -> None:
        """Update delivery flag or user action ('cancelled', 'paused', etc.) on a notification."""
        with self._connect() as conn:
            if delivered is not None and user_action is not None:
                conn.execute(
                    "UPDATE notifications SET delivered = ?, user_action = ? WHERE id = ?",
                    (1 if delivered else 0, user_action, notification_id),
                )
            elif delivered is not None:
                conn.execute(
                    "UPDATE notifications SET delivered = ? WHERE id = ?",
                    (1 if delivered else 0, notification_id),
                )
            elif user_action is not None:
                conn.execute(
                    "UPDATE notifications SET user_action = ? WHERE id = ?",
                    (user_action, notification_id),
                )

    def get_notification_history(self, limit: int = 100) -> list[dict[str, Any]]:
        """Fetch recent notification records ordered newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM notifications
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def cancel_upcoming_purchase(
        self,
        meal_date: str,
        reason: str = "Cancelled by user.",
    ) -> None:
        """Persist cancellation for a specific upcoming meal_date so scheduled runs skip it."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_overrides (meal_date, action, reason, created_at)
                VALUES (?, 'cancelled', ?, ?)
                ON CONFLICT(meal_date) DO UPDATE SET
                    action = 'cancelled',
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (meal_date, reason, now),
            )

    def clear_upcoming_cancellation(self, meal_date: str) -> None:
        """Remove a pending cancellation override for `meal_date`."""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM scheduled_overrides WHERE meal_date = ?",
                (meal_date,),
            )

    def get_upcoming_override(self, meal_date: str) -> dict[str, Any] | None:
        """Return any cancellation/pause override stored for `meal_date`."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_overrides WHERE meal_date = ?",
                (meal_date,),
            ).fetchone()
            return dict(row) if row else None

    def is_purchase_cancelled(self, meal_date: str) -> bool:
        """Return True if the upcoming purchase for `meal_date` has been cancelled."""
        override = self.get_upcoming_override(meal_date)
        return bool(override and override.get("action") == "cancelled")
