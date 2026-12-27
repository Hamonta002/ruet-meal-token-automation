"""Windows 11 desktop notifications with SQLite history, deduplication, and fallback delivery."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from datetime import datetime
from typing import Callable

from config.settings import MEAL_LABELS
from database.db_manager import DatabaseManager

logger = logging.getLogger("meal_token_automation.notifier")

# Registered Windows PowerShell AUMID works on Windows 10/11 desktop sessions
# without needing a packaged MSIX identity or custom Start Menu shortcut.
POWERSHELL_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)
APP_TITLE = "RUET Meal Token Automation"

EVENT_TITLES: dict[str, str] = {
    "reminder_30m": "Upcoming Meal Token Purchase (30 min)",
    "reminder_15m": "Upcoming Meal Token Purchase (15 min)",
    "reminder_10m": "Upcoming Meal Token Purchase (10 min)",
    "reminder_5m": "Upcoming Meal Token Purchase (5 min)",
    "reminder": "Upcoming Meal Token Purchase",
    "success": "Meal Token Purchased",
    "awaiting_confirmation": "Meal Token Ready for Approval",
    "unavailable": "Meal Token Unavailable",
    "insufficient_balance": "Insufficient Wallet Balance",
    "login_failed": "Portal Login Failed",
    "website_unavailable": "Website Unavailable",
    "payment_failed": "Meal Token Purchase Failed",
    "duplicate": "Duplicate Purchase Prevented",
    "cancelled": "Upcoming Purchase Cancelled",
    "paused": "Meal Token Schedule Paused",
}

# Title and message are passed through environment variables to avoid PowerShell injection.
# Uses WinRT ToastGeneric first and falls back to WinForms NotifyIcon balloon if WinRT
# rejects process identity (e.g. restricted sandbox or missing toast host).
_PS_TOAST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$title = [System.Security.SecurityElement]::Escape($env:MTA_TOAST_TITLE)
$body  = [System.Security.SecurityElement]::Escape($env:MTA_TOAST_BODY)
$aumid = $env:MTA_TOAST_AUMID
try {
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $template = "<toast><visual><binding template='ToastGeneric'><text>$title</text><text>$body</text></binding></visual></toast>"
    $xml.LoadXml($template)
    $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($aumid).Show($toast)
    exit 0
} catch {
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    $icon = New-Object System.Windows.Forms.NotifyIcon
    $icon.Icon = [System.Drawing.SystemIcons]::Information
    $icon.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::Info
    $icon.BalloonTipTitle = $env:MTA_TOAST_TITLE
    $icon.BalloonTipText = $env:MTA_TOAST_BODY
    $icon.Visible = $true
    $icon.ShowBalloonTip(8000)
    Start-Sleep -Milliseconds 1200
    $icon.Dispose()
    exit 0
}
"""

ToastSender = Callable[[str, str], bool]


def format_remaining_time(remaining_seconds: float) -> str:
    """Format remaining seconds cleanly for reminder notifications."""
    total_sec = max(0, int(round(remaining_seconds)))
    if total_sec < 60:
        return f"{total_sec} second{'s' if total_sec != 1 else ''}"
    minutes, seconds = divmod(total_sec, 60)
    if seconds == 0 or minutes >= 5:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{minutes}m {seconds}s"


def format_advance_reminder_message(
    *,
    scheduled_time: str,
    meal_type: str,
    meal_date: str,
    remaining_minutes: int | float,
) -> tuple[str, str]:
    """Build title and body containing all required advance-reminder fields."""
    meal_label = MEAL_LABELS.get(meal_type, meal_type.title())
    rem_text = format_remaining_time(remaining_minutes * 60)
    title = f"Meal Purchase in {rem_text}"
    body = (
        f"Scheduled time: {scheduled_time} | Meal: {meal_label} | "
        f"Purchase date: {meal_date} | Remaining: {rem_text}. "
        "Open the reminder popup or dashboard to cancel or pause."
    )
    return title, body


def _default_windows_toast_sender(title: str, message: str) -> bool:
    """Display a Windows 10/11 desktop notification (WinRT Toast with NotifyIcon fallback)."""
    if sys.platform != "win32":
        logger.info("[Notification] %s: %s", title, message)
        return True
    env = os.environ.copy()
    env["MTA_TOAST_TITLE"] = title
    env["MTA_TOAST_BODY"] = message
    env["MTA_TOAST_AUMID"] = POWERSHELL_AUMID
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                _PS_TOAST_SCRIPT,
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=12,
            creationflags=creationflags,
        )
        if result.returncode != 0:
            logger.warning(
                "Windows toast notification failed (exit %s): %s",
                result.returncode,
                (result.stderr or "").strip()[:240],
            )
            return False
        return True
    except Exception as exc:
        logger.warning("Could not deliver Windows toast notification: %s", exc)
        return False


class DesktopNotifier:
    """Dispatches Windows desktop notifications, prevents duplicates, and logs to SQLite."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        sender: ToastSender | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self.enabled = enabled
        self._sender = sender or _default_windows_toast_sender
        self._db = db

    def notify(
        self,
        event_type: str,
        title: str | None = None,
        message: str = "",
        *,
        dedupe_key: str | None = None,
        meal_date: str | None = None,
        scheduled_for: str | None = None,
    ) -> bool:
        """Send a desktop notification, deduplicating and storing history if `db` is attached."""
        resolved_title = (title or EVENT_TITLES.get(event_type, APP_TITLE)).strip()[:80]
        resolved_message = " ".join((message or "").split())[:260]

        notif_id: int | None = None
        if self._db is not None:
            notif_id = self._db.try_claim_notification(
                event_type=event_type,
                title=resolved_title,
                message=resolved_message,
                dedupe_key=dedupe_key,
                meal_date=meal_date,
                scheduled_for=scheduled_for,
            )
            if notif_id is None:
                logger.info(
                    "Skipped duplicate notification (dedupe_key=%s).", dedupe_key
                )
                return False

        logger.info("Notify [%s] %s — %s", event_type, resolved_title, resolved_message)
        if not self.enabled:
            if self._db is not None and notif_id is not None:
                self._db.update_notification_status(notif_id, delivered=False)
            return False

        delivered = False
        try:
            delivered = bool(self._sender(resolved_title, resolved_message))
        except Exception as exc:
            logger.warning("Notifier sender raised unexpectedly: %s", exc)
            delivered = False

        if self._db is not None and notif_id is not None:
            self._db.update_notification_status(notif_id, delivered=delivered)
        return delivered

    def send_advance_reminder(
        self,
        *,
        scheduled_dt: datetime,
        meal_type: str,
        meal_date: str,
        lead_minutes: int,
        remaining_minutes: float,
    ) -> bool:
        """Send a deduplicated advance reminder containing time, meal, date, and countdown."""
        scheduled_time = scheduled_dt.strftime("%H:%M")
        scheduled_for = scheduled_dt.strftime("%Y-%m-%d %H:%M")
        event_type = f"reminder_{lead_minutes}m"
        dedupe_key = f"reminder:{scheduled_dt.strftime('%Y-%m-%d')}:{scheduled_time}:{meal_date}:{lead_minutes}m"
        title, body = format_advance_reminder_message(
            scheduled_time=scheduled_time,
            meal_type=meal_type,
            meal_date=meal_date,
            remaining_minutes=remaining_minutes,
        )
        return self.notify(
            event_type,
            title=title,
            message=body,
            dedupe_key=dedupe_key,
            meal_date=meal_date,
            scheduled_for=scheduled_for,
        )
