"""Headless Telegram Bot notifier and interactive command/scheduler service for Android & iOS."""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from config.settings import (
    AppConfig,
    ConfigValidationError,
    MAX_REMINDER_MINUTES,
    MEAL_LABELS,
    MIN_REMINDER_MINUTES,
    VALID_MEAL_TYPES,
    compute_reminder_lead_minutes,
    compute_target_meal_date,
    next_scheduled_datetime,
    save_config,
    should_run_on_date,
)
from database.db_manager import DatabaseManager
from notifications.notifier import EVENT_TITLES, format_remaining_time

logger = logging.getLogger("meal_token_automation.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"

HttpCallFn = Callable[[str, dict[str, Any], float], dict[str, Any]]
NowFn = Callable[[], datetime]


class TelegramAPIError(RuntimeError):
    """Raised when Telegram Bot API returns an error or network failure."""


def _default_http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Minimal stdlib JSON POST helper so Linux/Docker servers need zero extra HTTP packages."""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        raise TelegramAPIError(f"Telegram HTTP {exc.code}: {body}") from exc
    except Exception as exc:
        # Avoid leaking URL containing the bot token in exception text.
        raise TelegramAPIError(f"Telegram request failed: {exc.__class__.__name__}") from exc


class TelegramClient:
    """Thin wrapper over Telegram Bot API long-polling and messaging endpoints."""

    def __init__(self, bot_token: str, http_fn: HttpCallFn | None = None) -> None:
        clean_token = bot_token.strip()
        if not clean_token:
            raise ValueError("TELEGRAM_BOT_TOKEN cannot be empty.")
        self._bot_token = clean_token
        self._http_fn = http_fn or _default_http_post

    def _call(
        self,
        method: str,
        payload: dict[str, Any],
        timeout: float = 15.0,
    ) -> Any:
        url = f"{TELEGRAM_API_BASE}/bot{self._bot_token}/{method}"
        resp = self._http_fn(url, payload, timeout)
        if not resp.get("ok"):
            desc = str(resp.get("description", "Unknown Telegram API error"))[:200]
            raise TelegramAPIError(f"Telegram API {method} failed: {desc}")
        return resp.get("result")

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:3900],
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("sendMessage", payload, timeout=15.0)

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:3900],
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self._call("editMessageText", payload, timeout=15.0)

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str = "",
        show_alert: bool = False,
    ) -> Any:
        return self._call(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": text[:190],
                "show_alert": show_alert,
            },
            timeout=10.0,
        )

    def get_updates(
        self,
        *,
        offset: int | None = None,
        timeout: int = 25,
    ) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload, timeout=float(timeout) + 10.0)
        return result if isinstance(result, list) else []


def build_reminder_keyboard(meal_date: str) -> dict[str, Any]:
    """Build inline Buy Now / Cancel / Pause buttons shown inside Telegram reminder pushes."""
    return {
        "inline_keyboard": [
            [
                {"text": "🛒 Buy Now", "callback_data": f"buy_now:{meal_date}"},
            ],
            [
                {"text": "❌ Cancel Purchase", "callback_data": f"cancel:{meal_date}"},
                {"text": "⏸ Pause Schedule", "callback_data": "pause"},
            ],
        ]
    }


def _event_emoji(event_type: str) -> str:
    if event_type == "success":
        return "✅"
    if event_type.startswith("reminder"):
        return "⏰"
    if event_type in ("cancelled", "paused"):
        return "⏹"
    if event_type == "duplicate":
        return "ℹ️"
    if event_type in ("awaiting_confirmation", "dry_run_ok"):
        return "📋"
    return "⚠️"


class TelegramNotifier:
    """Sends push notifications to a single authorized Telegram user with SQLite dedupe."""

    def __init__(
        self,
        client: TelegramClient,
        chat_id: int,
        *,
        enabled: bool = True,
        db: DatabaseManager | None = None,
    ) -> None:
        self.client = client
        self.chat_id = chat_id
        self.enabled = enabled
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
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        """Send a Telegram push notification, persisting history and preventing duplicates."""
        resolved_title = (title or EVENT_TITLES.get(event_type, "RUET Meal Token")).strip()[:100]
        resolved_message = " ".join((message or "").split())[:1000]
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
                logger.info("Skipped duplicate Telegram notification (%s).", dedupe_key)
                return False

        logger.info("Telegram [%s] %s — %s", event_type, resolved_title, resolved_message)
        if not self.enabled:
            if self._db is not None and notif_id is not None:
                self._db.update_notification_status(notif_id, delivered=False)
            return False

        text = f"{_event_emoji(event_type)} {resolved_title}\n{resolved_message}".strip()
        delivered = False
        try:
            self.client.send_message(self.chat_id, text, reply_markup=reply_markup)
            delivered = True
        except Exception as exc:
            logger.warning("Telegram notification delivery failed (%s): %s", event_type, exc)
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
        """Send a deduplicated advance reminder push with interactive Cancel/Pause buttons."""
        sched_time = scheduled_dt.strftime("%H:%M")
        sched_for = scheduled_dt.strftime("%Y-%m-%d %H:%M")
        meal_label = MEAL_LABELS.get(meal_type, meal_type.title())
        rem_text = format_remaining_time(remaining_minutes * 60)
        dedupe_key = f"tg_reminder:{scheduled_dt.strftime('%Y-%m-%d')}:{sched_time}:{meal_date}:{lead_minutes}m"
        title = f"Meal Purchase in {rem_text}"
        body = (
            f"Scheduled time: {sched_time}\n"
            f"Selected meal: {meal_label}\n"
            f"Purchase date: {meal_date}\n"
            f"Remaining: {rem_text}\n\n"
            "Tap a button below to buy now, cancel this purchase, or pause the schedule."
        )
        # Preserve newlines inside Telegram message by sending through notify() with custom formatting.
        notif_id: int | None = None
        if self._db is not None:
            notif_id = self._db.try_claim_notification(
                event_type=f"reminder_{lead_minutes}m",
                title=title,
                message=f"Time: {sched_time} | Meal: {meal_label} | Date: {meal_date} | Remaining: {rem_text}",
                dedupe_key=dedupe_key,
                meal_date=meal_date,
                scheduled_for=sched_for,
            )
            if notif_id is None:
                logger.info("Skipped duplicate Telegram reminder (%s).", dedupe_key)
                return False

        if not self.enabled:
            if self._db is not None and notif_id is not None:
                self._db.update_notification_status(notif_id, delivered=False)
            return False

        delivered = False
        try:
            self.client.send_message(
                self.chat_id,
                f"⏰ {title}\n\n{body}",
                reply_markup=build_reminder_keyboard(meal_date),
            )
            delivered = True
        except Exception as exc:
            logger.warning("Failed to send Telegram advance reminder: %s", exc)

        if self._db is not None and notif_id is not None:
            self._db.update_notification_status(notif_id, delivered=delivered)
        return delivered


class TelegramBotService:
    """24/7 headless scheduler + authorized Telegram bot controller for Android & iOS."""

    def __init__(
        self,
        *,
        client: TelegramClient,
        allowed_user_id: int,
        config: AppConfig,
        db: DatabaseManager,
        run_purchase_fn: Callable[[AppConfig, str, str | None], object],
        config_path: Path | None = None,
        timezone_name: str = "Asia/Dhaka",
        now_fn: NowFn | None = None,
    ) -> None:
        if allowed_user_id <= 0:
            raise ValueError("TELEGRAM_ALLOWED_USER_ID must be a positive integer.")
        self.client = client
        self.allowed_user_id = allowed_user_id
        self.config = config
        self.db = db
        self.run_purchase_fn = run_purchase_fn
        self.config_path = config_path
        self.tz = ZoneInfo(timezone_name)
        self.timezone_name = timezone_name
        self._now_fn = now_fn or (lambda: datetime.now(self.tz).replace(tzinfo=None))

        self.notifier = TelegramNotifier(
            client,
            allowed_user_id,
            enabled=config.desktop_notifications,
            db=db,
        )
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._run_in_progress = threading.Event()
        self._update_offset: int | None = None
        self._triggered_runs: set[str] = set()
        self._fired_reminders: set[tuple[str, int]] = set()

    def stop(self) -> None:
        self._stop_event.set()

    def _is_authorized(self, user_id: int | None, chat_id: int | None) -> bool:
        return user_id == self.allowed_user_id and chat_id == self.allowed_user_id

    def _persist_config(self) -> None:
        if self.config_path is not None:
            save_config(self.config, self.config_path)
        else:
            save_config(self.config)

    # ------------------------------------------------------------ Update Routing
    def handle_update(self, update: dict[str, Any]) -> None:
        """Process a single Telegram update, strictly rejecting unauthorized senders."""
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        if "message" in update:
            self._handle_message(update["message"])

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        from_id = (cb.get("from") or {}).get("id")
        msg = cb.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        msg_id = msg.get("message_id")
        data = str(cb.get("data", ""))

        if not self._is_authorized(from_id, chat_id):
            logger.warning("Ignored unauthorized Telegram callback query.")
            return

        if data.startswith("buy_now:"):
            self._handle_buy_now_callback(cb_id, msg, msg_id, data.split(":", 1)[1].strip())
            return

        if data.startswith("cancel:"):
            meal_date = data.split(":", 1)[1].strip()
            self.db.cancel_upcoming_purchase(meal_date, reason="Cancelled via Telegram button.")
            self.db.log_event("INFO", "telegram", "cancelled", f"Cancelled upcoming purchase for {meal_date} via Telegram.")
            self.client.answer_callback_query(cb_id, f"Cancelled purchase for {meal_date}")
            if msg_id is not None:
                orig = str(msg.get("text", "")).strip()
                try:
                    self.client.edit_message_text(
                        self.allowed_user_id,
                        int(msg_id),
                        f"{orig}\n\n❌ CANCELLED for {meal_date}. Send /resume to undo.",
                    )
                except Exception:
                    pass
            return

        if data == "pause":
            with self._lock:
                self.config.schedule_enabled = False
                self._persist_config()
            self.db.log_event("INFO", "telegram", "paused", "Daily schedule paused via Telegram button.")
            self.client.answer_callback_query(cb_id, "Schedule paused.")
            if msg_id is not None:
                orig = str(msg.get("text", "")).strip()
                try:
                    self.client.edit_message_text(
                        self.allowed_user_id,
                        int(msg_id),
                        f"{orig}\n\n⏸ SCHEDULE PAUSED. Send /enable to resume.",
                    )
                except Exception:
                    pass
            return

        self.client.answer_callback_query(cb_id, "Unknown action.")

    def _handle_buy_now_callback(
        self,
        cb_id: str,
        msg: dict[str, Any],
        msg_id: int | None,
        meal_date: str,
    ) -> None:
        """Execute an explicitly requested one-tap purchase from a current reminder message."""
        expected_date = self._upcoming_meal_date()
        if meal_date != expected_date:
            self.client.answer_callback_query(
                cb_id,
                f"Reminder expired (current target is {expected_date}).",
                show_alert=True,
            )
            return

        if self.db.has_active_purchase(meal_date):
            self.client.answer_callback_query(cb_id, f"Already purchased for {meal_date}.")
            if msg_id is not None:
                orig = str(msg.get("text", "")).strip()
                try:
                    self.client.edit_message_text(
                        self.allowed_user_id,
                        int(msg_id),
                        f"{orig}\n\n✅ Already purchased for {meal_date}.",
                    )
                except Exception:
                    pass
            return

        if self._run_in_progress.is_set():
            self.client.answer_callback_query(cb_id, "A purchase run is already in progress.")
            return

        # Clear any pending cancellation and suppress the scheduled timer/follow-up reminders
        # for this run slot so the scheduled tick will not fire a duplicate run.
        self.db.clear_upcoming_cancellation(meal_date)
        now = self._now_fn()
        hour_str, minute_str = self.config.schedule_time.split(":")
        scheduled_dt = now.replace(hour=int(hour_str), minute=int(minute_str), second=0, microsecond=0)
        if (now - scheduled_dt).total_seconds() > 6 * 3600:
            scheduled_dt += timedelta(days=1)
        run_key = scheduled_dt.strftime("%Y-%m-%dT%H:%M")
        self._triggered_runs.add(run_key)
        for lead in {5, 10, 15, 30, self.config.reminder_minutes_before}:
            self._fired_reminders.add((run_key, lead))

        self.db.log_event(
            "INFO",
            "telegram",
            "buy_now",
            f"Immediate Buy Now triggered via Telegram for {meal_date}.",
        )
        self.client.answer_callback_query(cb_id, f"Starting immediate purchase for {meal_date}...")
        if msg_id is not None:
            orig = str(msg.get("text", "")).strip()
            try:
                self.client.edit_message_text(
                    self.allowed_user_id,
                    int(msg_id),
                    f"{orig}\n\n🛒 BUY NOW tapped — purchasing {meal_date}...",
                )
            except Exception:
                pass

        # One-tap Buy Now acts as explicit user confirmation for THIS purchase only;
        # it does not mutate or persist unattended auto_mode_confirmed on disk.
        self._trigger_background_run(
            trigger_source="telegram_buy_now",
            mode_override="auto",
            single_run_confirm_auto=True,
        )

    def _handle_message(self, msg: dict[str, Any]) -> None:
        from_id = (msg.get("from") or {}).get("id")
        chat_id = (msg.get("chat") or {}).get("id")
        text = str(msg.get("text", "")).strip()

        if not self._is_authorized(from_id, chat_id):
            logger.warning("Ignored unauthorized Telegram message.")
            return
        if not text:
            return

        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].lower() if len(parts) > 1 else ""

        if cmd in ("/start", "/help"):
            self._reply(self._help_text())
        elif cmd == "/status":
            self._reply(self._status_text())
        elif cmd == "/cancel":
            meal_date = self._upcoming_meal_date()
            self.db.cancel_upcoming_purchase(meal_date, reason="Cancelled via Telegram command.")
            self.db.log_event("INFO", "telegram", "cancelled", f"Cancelled {meal_date} via /cancel.")
            self._reply(f"❌ Cancelled upcoming meal token purchase for {meal_date}.\nSend /resume to undo.")
        elif cmd == "/resume":
            meal_date = self._upcoming_meal_date()
            self.db.clear_upcoming_cancellation(meal_date)
            self.db.log_event("INFO", "telegram", "resumed", f"Cleared cancellation for {meal_date} via /resume.")
            self._reply(f"✅ Upcoming purchase for {meal_date} is active again.")
        elif cmd == "/pause":
            with self._lock:
                self.config.schedule_enabled = False
                self._persist_config()
            self._reply("⏸ Daily schedule paused. Send /enable to turn it back on.")
        elif cmd in ("/enable", "/unpause"):
            with self._lock:
                self.config.schedule_enabled = True
                self._persist_config()
            self._reply(f"▶️ Daily schedule enabled at {self.config.schedule_time} ({self.timezone_name}).")
        elif cmd == "/meal":
            self._handle_meal_cmd(arg)
        elif cmd == "/time":
            self._handle_time_cmd(arg)
        elif cmd == "/reminder":
            self._handle_reminder_cmd(arg)
        elif cmd == "/second5":
            self._handle_second5_cmd(arg)
        elif cmd == "/history":
            self._reply(self._history_text())
        elif cmd == "/dryrun":
            self._trigger_background_run(trigger_source="dry_run", mode_override="dry_run")
        elif cmd == "/run":
            self._trigger_background_run(trigger_source="manual", mode_override=None)
        else:
            self._reply("Unknown command. Send /help to see available commands.")

    def _reply(self, text: str) -> None:
        try:
            self.client.send_message(self.allowed_user_id, text)
        except Exception as exc:
            logger.warning("Could not send Telegram reply: %s", exc)

    def _upcoming_meal_date(self) -> str:
        now = self._now_fn()
        return compute_target_meal_date(now.date()).isoformat()

    def _handle_meal_cmd(self, arg: str) -> None:
        if arg not in VALID_MEAL_TYPES:
            self._reply("Usage: /meal lunch | dinner | both")
            return
        with self._lock:
            self.config.meal_type = arg
            self._persist_config()
        self._reply(f"🍽 Meal updated to {MEAL_LABELS[arg]}.")

    def _handle_time_cmd(self, arg: str) -> None:
        old = self.config.schedule_time
        try:
            with self._lock:
                self.config.schedule_time = arg
                self.config.validate()
                self._persist_config()
            self._reply(f"🕒 Daily purchase time updated to {arg} ({self.timezone_name}).")
        except ConfigValidationError as exc:
            with self._lock:
                self.config.schedule_time = old
            self._reply(f"⚠️ {exc}")

    def _handle_reminder_cmd(self, arg: str) -> None:
        try:
            minutes = int(arg)
            if not (MIN_REMINDER_MINUTES <= minutes <= MAX_REMINDER_MINUTES):
                raise ValueError
        except ValueError:
            self._reply(
                f"Usage: /reminder <minutes> ({MIN_REMINDER_MINUTES}-{MAX_REMINDER_MINUTES}, e.g. /reminder 50)"
            )
            return
        with self._lock:
            self.config.advance_notifications_enabled = True
            self.config.reminder_minutes_before = minutes
            self._persist_config()
        self._reply(f"⏰ Advance reminder set to {minutes} minutes before purchase.")

    def _handle_second5_cmd(self, arg: str) -> None:
        if arg not in ("on", "off"):
            self._reply("Usage: /second5 on | off")
            return
        with self._lock:
            self.config.second_reminder_5min = (arg == "on")
            self._persist_config()
        self._reply(f"🔔 Optional 5-minute reminder turned {arg.upper()}.")

    def _help_text(self) -> str:
        return (
            "RUET Meal Token Bot Commands:\n"
            "/status — Schedule, reminders & last run\n"
            "/cancel — Cancel upcoming purchase\n"
            "/resume — Undo cancellation\n"
            "/pause — Pause daily schedule\n"
            "/enable — Re-enable daily schedule\n"
            "/meal lunch|dinner|both — Change meal\n"
            "/time HH:MM — Change daily purchase time\n"
            "/reminder <min> — Change lead time (1-1440 min)\n"
            "/second5 on|off — Toggle 5-min reminder\n"
            "/dryrun — Safe test without buying\n"
            "/run — Run now using configured mode\n"
            "/history — Recent purchases & notifications"
        )

    def _status_text(self) -> str:
        now = self._now_fn()
        cfg = self.config
        upcoming = compute_target_meal_date(now.date()).isoformat()
        cancelled = self.db.is_purchase_cancelled(upcoming)
        nxt = next_scheduled_datetime(cfg, now=now)
        leads = compute_reminder_lead_minutes(cfg)
        last = self.db.get_last_execution()
        mode_txt = (
            "Auto (Confirmed)"
            if (cfg.purchase_mode == "auto" and cfg.auto_mode_confirmed)
            else ("Auto (Unconfirmed)" if cfg.purchase_mode == "auto" else "Semi-Auto")
        )
        lines = [
            "📊 RUET Meal Token Bot Status",
            f"Server time: {now.strftime('%Y-%m-%d %H:%M')} ({self.timezone_name})",
            f"Meal: {MEAL_LABELS.get(cfg.meal_type, cfg.meal_type)}",
            f"Mode: {mode_txt}",
            f"Schedule: {'ENABLED' if cfg.schedule_enabled else 'PAUSED'} at {cfg.schedule_time}",
            f"Days: {', '.join(d.upper() for d in cfg.schedule_days)}",
            f"Reminders: {leads if leads else 'Disabled'} min before",
            f"Next run: {nxt.strftime('%a %d %b %Y %H:%M') if nxt else 'Paused'}",
            f"Upcoming {upcoming}: {'CANCELLED' if cancelled else 'Active'}",
        ]
        if last:
            lines.append(f"Last run: [{last['status']}] {last['message']}")
        else:
            lines.append("Last run: None yet")
        return "\n".join(lines)

    def _history_text(self) -> str:
        purchases = self.db.get_purchase_history(limit=5)
        lines = ["🧾 Recent Purchases:"]
        if not purchases:
            lines.append("• None recorded yet.")
        else:
            for p in purchases:
                price_txt = f"Tk {p['price']:.2f}" if p["price"] is not None else "-"
                lines.append(f"• {p['meal_date']} | {p['meal_type']} | {price_txt} | {p['status']}")
        notifs = self.db.get_notification_history(limit=5)
        lines.append("\n🔔 Recent Notifications:")
        if not notifs:
            lines.append("• None yet.")
        else:
            for n in notifs:
                ts = str(n["created_at"])[:16].replace("T", " ")
                lines.append(f"• {ts} | {n['event_type']} | {n['title']}")
        return "\n".join(lines)

    def _trigger_background_run(
        self,
        *,
        trigger_source: str,
        mode_override: str | None,
        single_run_confirm_auto: bool = False,
    ) -> None:
        if self._run_in_progress.is_set():
            self._reply("⏳ An automation run is already in progress.")
            return
        label = mode_override or self.config.purchase_mode
        self._reply(f"🚀 Starting {label} run ({trigger_source})...")

        def worker() -> None:
            self._run_in_progress.set()
            try:
                with self._lock:
                    snapshot_cfg = AppConfig.from_dict(self.config.to_dict())
                if single_run_confirm_auto:
                    snapshot_cfg.purchase_mode = "auto"
                    snapshot_cfg.auto_mode_confirmed = True
                res = self.run_purchase_fn(snapshot_cfg, trigger_source, mode_override)
                status = getattr(res, "status", "done")
                message = getattr(res, "message", "Run completed.")
                if trigger_source == "dry_run":
                    self.notifier.notify("dry_run_ok", "Dry-Run Complete", message)
                elif status not in ("success", "skipped_duplicate", "insufficient_balance", "unavailable", "login_failed", "website_unavailable", "payment_failed"):
                    self.notifier.notify(status, message=message)
            except Exception as exc:
                logger.exception("Background Telegram-triggered run failed")
                self.notifier.notify("website_unavailable", "Run Error", str(exc))
            finally:
                self._run_in_progress.clear()

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------ Scheduler Tick
    def process_schedule_tick(self, now: datetime | None = None) -> None:
        """Check whether an advance reminder or scheduled purchase is due at `now`."""
        current = now or self._now_fn()
        with self._lock:
            cfg = AppConfig.from_dict(self.config.to_dict())
        self.notifier.enabled = cfg.desktop_notifications

        if not cfg.schedule_enabled:
            return

        hour_str, minute_str = cfg.schedule_time.split(":")
        today_sched = current.replace(
            hour=int(hour_str),
            minute=int(minute_str),
            second=0,
            microsecond=0,
        )
        # Support midnight wrap-around (e.g. 23:50 reminder for a 00:05 purchase).
        candidates = [today_sched, today_sched + timedelta(days=1)]
        for scheduled_dt in candidates:
            eligible, _ = should_run_on_date(cfg, scheduled_dt.date())
            if not eligible:
                continue

            run_key = scheduled_dt.strftime("%Y-%m-%dT%H:%M")
            meal_date_iso = compute_target_meal_date(scheduled_dt.date()).isoformat()
            if self.db.is_purchase_cancelled(meal_date_iso) or self.db.has_active_purchase(meal_date_iso):
                continue

            remaining_sec = (scheduled_dt - current).total_seconds()
            leads = compute_reminder_lead_minutes(cfg)

            if remaining_sec > 0 and leads:
                remaining_min = remaining_sec / 60.0
                due = [
                    m for m in leads
                    if (run_key, m) not in self._fired_reminders and remaining_min <= m + 0.05
                ]
                if due:
                    closest = min(due)
                    for skipped in due:
                        self._fired_reminders.add((run_key, skipped))
                    self.notifier.send_advance_reminder(
                        scheduled_dt=scheduled_dt,
                        meal_type=cfg.meal_type,
                        meal_date=meal_date_iso,
                        lead_minutes=closest,
                        remaining_minutes=remaining_min,
                    )

            if -600 < remaining_sec <= 0 and run_key not in self._triggered_runs:
                self._triggered_runs.add(run_key)
                if not self._run_in_progress.is_set():
                    self._trigger_background_run(trigger_source="scheduled", mode_override=None)

    def poll_updates_once(self, timeout: int = 20) -> int:
        """Fetch and handle one batch of Telegram long-poll updates."""
        updates = self.client.get_updates(offset=self._update_offset, timeout=timeout)
        for upd in updates:
            upd_id = upd.get("update_id")
            if isinstance(upd_id, int):
                self._update_offset = upd_id + 1
            try:
                self.handle_update(upd)
            except Exception as exc:
                logger.warning("Error handling Telegram update: %s", exc)
        return len(updates)

    def run_forever(self, tick_seconds: float = 5.0) -> None:
        """Run the scheduler tick thread and Telegram long-polling loop until stopped."""
        def _scheduler_loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.process_schedule_tick()
                except Exception as exc:
                    logger.exception("Scheduler tick error: %s", exc)
                self._stop_event.wait(timeout=tick_seconds)

        sched_thread = threading.Thread(target=_scheduler_loop, daemon=True)
        sched_thread.start()

        logger.info("TelegramBotService started (timezone=%s).", self.timezone_name)
        try:
            self._reply(
                f"🤖 RUET Meal Token Bot is online.\n"
                f"Timezone: {self.timezone_name}\n"
                f"Send /status or /help anytime."
            )
            while not self._stop_event.is_set():
                try:
                    self.poll_updates_once(timeout=20)
                except Exception as exc:
                    logger.warning("Telegram polling error: %s", exc)
                    self._stop_event.wait(timeout=5.0)
        finally:
            self._stop_event.set()
            sched_thread.join(timeout=5.0)
            logger.info("TelegramBotService stopped.")
