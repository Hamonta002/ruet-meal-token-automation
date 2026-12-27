"""Headless Linux / VPS / Raspberry Pi / Docker entrypoint with Telegram Bot notifications."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from automation.purchase import run_automation
from config.settings import (
    AppConfig,
    CredentialManager,
    DEFAULT_CONFIG_PATH,
    DEFAULT_DB_PATH,
    DEFAULT_STORAGE_STATE_PATH,
    configure_logging,
    ensure_directories,
    load_config,
    save_config,
)
from database.db_manager import DatabaseManager
from notifications.telegram_bot import TelegramBotService, TelegramClient, TelegramNotifier


class EnvKeyringBackend:
    """Read-only keyring adapter backed by PORTAL_PASSWORD environment variable for Linux servers."""

    def get_password(self, service_name: str, username: str) -> str | None:
        return os.environ.get("PORTAL_PASSWORD") or None

    def set_password(self, service_name: str, username: str, password: str) -> None:
        raise RuntimeError("Set PORTAL_PASSWORD in server environment / .env file.")

    def delete_password(self, service_name: str, username: str) -> None:
        raise RuntimeError("Remove PORTAL_PASSWORD from server environment / .env file.")


def _load_server_config(config_path: Path) -> AppConfig:
    cfg = load_config(config_path)
    # Apply safe environment overrides on headless servers without persisting secrets.
    if os.environ.get("PORTAL_USERNAME"):
        cfg.username = os.environ["PORTAL_USERNAME"].strip()
    if os.environ.get("PORTAL_BASE_URL"):
        cfg.base_url = os.environ["PORTAL_BASE_URL"].strip()
    cfg.browser_channel = os.environ.get("BROWSER_CHANNEL", "chromium").strip() or "chromium"
    cfg.headless = True

    if os.environ.get("MEAL_TYPE"):
        cfg.meal_type = os.environ["MEAL_TYPE"].strip().lower()
    if os.environ.get("SCHEDULE_TIME"):
        cfg.schedule_time = os.environ["SCHEDULE_TIME"].strip()
    if os.environ.get("AUTO_MODE_CONFIRMED", "").lower() in ("1", "true", "yes"):
        cfg.purchase_mode = os.environ.get("PURCHASE_MODE", "auto").strip().lower()
        cfg.auto_mode_confirmed = True
    if os.environ.get("SCHEDULE_ENABLED", "").lower() in ("1", "true", "yes"):
        cfg.schedule_enabled = True
    if os.environ.get("REMINDER_MINUTES"):
        cfg.reminder_minutes_before = int(os.environ["REMINDER_MINUTES"].strip())
    if os.environ.get("SECOND_REMINDER_5MIN", "").lower() in ("1", "true", "yes"):
        cfg.second_reminder_5min = True
    cfg.validate()
    return cfg


def validate_required_env() -> list[str]:
    """Return list of missing or invalid required server environment variables (no values leaked)."""
    missing: list[str] = []
    for key in ("PORTAL_USERNAME", "PORTAL_PASSWORD", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_ID"):
        if not os.environ.get(key, "").strip():
            missing.append(key)
    uid = os.environ.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    if uid:
        try:
            if int(uid) <= 0:
                missing.append("TELEGRAM_ALLOWED_USER_ID (must be a positive integer)")
        except ValueError:
            missing.append("TELEGRAM_ALLOWED_USER_ID (must be numeric)")
    return missing


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meal_token_server",
        description="Always-on headless server + Telegram Bot controller for Android & iOS.",
    )
    parser.add_argument("--check-env", action="store_true", help="Validate required env vars without exposing secrets.")
    parser.add_argument("--dry-run", action="store_true", help="Run a single dry-run test and report result to Telegram.")
    parser.add_argument("--send-test", action="store_true", help="Send a test notification to your Telegram app.")
    return parser


def main(argv: list[str] | None = None) -> int:
    ensure_directories()
    configure_logging()
    args = build_parser().parse_args(argv)

    missing = validate_required_env()
    if args.check_env:
        if missing:
            print("Missing/invalid env vars: " + ", ".join(missing), file=sys.stderr)
            return 1
        print("Environment check OK (all required secrets present; values not shown).")
        return 0

    if missing:
        print("Cannot start server. Missing/invalid env vars: " + ", ".join(missing), file=sys.stderr)
        return 1

    config_path = Path(os.environ.get("CONFIG_PATH", str(DEFAULT_CONFIG_PATH)))
    db_path = Path(os.environ.get("DB_PATH", str(DEFAULT_DB_PATH)))
    storage_state_path = Path(os.environ.get("STORAGE_STATE_PATH", str(DEFAULT_STORAGE_STATE_PATH)))
    tz_name = os.environ.get("TZ", "Asia/Dhaka").strip() or "Asia/Dhaka"

    cfg = _load_server_config(config_path)
    save_config(cfg, config_path)
    db = DatabaseManager(db_path)
    creds = CredentialManager(backend=EnvKeyringBackend())
    client = TelegramClient(os.environ["TELEGRAM_BOT_TOKEN"])
    allowed_uid = int(os.environ["TELEGRAM_ALLOWED_USER_ID"].strip())
    notifier = TelegramNotifier(client, allowed_uid, enabled=True, db=db)

    if args.send_test:
        ok = notifier.notify(
            "awaiting_confirmation",
            "RUET Meal Token Bot Test",
            f"Android Telegram push notifications are working (timezone: {tz_name}).",
        )
        print(f"Test Telegram notification sent={ok}")
        return 0 if ok else 1

    if args.dry_run:
        summary = run_automation(
            cfg,
            db,
            creds,
            notifier=notifier,
            mode_override="dry_run",
            trigger_source="dry_run",
            storage_state_path=storage_state_path,
            hold_for_manual_approval=False,
        )
        notifier.notify("dry_run_ok", "Server Dry-Run Result", summary.message)
        print(f"[{summary.status}] {summary.message}")
        return 0 if summary.status in ("dry_run_ok", "skipped_duplicate") else 1

    def _run_fn(run_cfg: AppConfig, trigger_source: str, mode_override: str | None):
        return run_automation(
            run_cfg,
            db,
            creds,
            notifier=notifier,
            mode_override=mode_override,
            trigger_source=trigger_source,
            storage_state_path=storage_state_path,
            hold_for_manual_approval=False,
        )

    service = TelegramBotService(
        client=client,
        allowed_user_id=allowed_uid,
        config=cfg,
        db=db,
        run_purchase_fn=_run_fn,
        config_path=config_path,
        timezone_name=tz_name,
    )

    def _handle_signal(signum: int, _frame: object) -> None:
        service.stop()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    service.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
