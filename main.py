"""CLI and desktop GUI entrypoint for RUET Meal Token Automation."""

from __future__ import annotations

import argparse
import getpass
import sys
from datetime import datetime, timedelta
from pathlib import Path

# Ensure package imports work when invoked from any working directory (e.g., Task Scheduler).
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from automation.purchase import run_automation
from config.settings import (
    CredentialManager,
    compute_reminder_lead_minutes,
    compute_target_meal_date,
    compute_trigger_time_and_days,
    configure_logging,
    ensure_directories,
    load_config,
    next_reminder_datetimes,
    next_scheduled_datetime,
    save_config,
)
from database.db_manager import DatabaseManager
from notifications.notifier import DesktopNotifier
from scheduler.task_scheduler import WindowsTaskScheduler, run_scheduled_cycle

_OK_STATUSES = {
    "success",
    "dry_run_ok",
    "skipped_duplicate",
    "skipped_holiday",
    "skipped_schedule",
    "cancelled",
    "paused",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meal_token_automation",
        description="Automated next-day meal token assistant for RUET Student Portal.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--gui", action="store_true", help="Launch the desktop dashboard (default).")
    group.add_argument("--run-scheduled", action="store_true", help="Run advance reminders and scheduled purchase (used by Task Scheduler).")
    group.add_argument("--run-now", action="store_true", help="Execute a manual run immediately.")
    group.add_argument("--dry-run", action="store_true", help="Test login, selection, and duplicate checks without buying.")
    group.add_argument("--status", action="store_true", help="Print configuration, schedule, reminder, and execution status.")
    group.add_argument("--set-credentials", action="store_true", help="Store portal email/password in Windows Credential Manager.")
    group.add_argument("--cancel-upcoming", action="store_true", help="Cancel tomorrow's upcoming scheduled meal purchase.")
    group.add_argument("--resume-upcoming", action="store_true", help="Clear cancellation for tomorrow's upcoming scheduled meal purchase.")
    group.add_argument("--pause-schedule", action="store_true", help="Pause the daily schedule and disable the Windows task.")
    group.add_argument("--resume-schedule", action="store_true", help="Resume the daily schedule and re-enable the Windows task.")
    group.add_argument("--test-reminder", action="store_true", help="Send a test advance reminder toast and popup.")
    group.add_argument("--reminder-popup", action="store_true", help="Internal: show compact Cancel/Pause reminder popup.")
    group.add_argument("--register-task", action="store_true", help="Create or update the Windows Task Scheduler task.")
    group.add_argument("--enable-task", action="store_true", help="Enable the Windows scheduled task.")
    group.add_argument("--disable-task", action="store_true", help="Disable the Windows scheduled task.")
    group.add_argument("--delete-task", action="store_true", help="Delete the Windows scheduled task.")

    parser.add_argument("--mode", choices=("semi_auto", "auto", "dry_run"), help="Override mode for --run-now or --run-scheduled.")
    parser.add_argument("--meal", choices=("lunch", "dinner", "both"), help="Override meal type for a single run or popup.")
    parser.add_argument("--skip-wait", action="store_true", help="For --run-scheduled: execute immediately without waiting for reminder window.")
    parser.add_argument("--scheduled-at", help="Internal: ISO minute timestamp (YYYY-MM-DDTHH:MM) for --reminder-popup.")
    parser.add_argument("--meal-date", help="Internal: meal date (YYYY-MM-DD) for --reminder-popup.")
    return parser


def _print_status() -> int:
    cfg = load_config()
    creds = CredentialManager()
    db = DatabaseManager()
    sched = WindowsTaskScheduler()
    nxt = next_scheduled_datetime(cfg)
    rems = next_reminder_datetimes(cfg)
    trig_time, trig_days = compute_trigger_time_and_days(cfg)
    leads = compute_reminder_lead_minutes(cfg)
    upcoming_meal_date = compute_target_meal_date().isoformat()
    cancelled = db.is_purchase_cancelled(upcoming_meal_date)
    task = sched.get_status()
    last = db.get_last_execution()

    print("=== RUET Meal Token Automation Status ===")
    print(f"Portal URL:       {cfg.normalized_base_url()}")
    print(f"Account:          {cfg.username or '(not set)'}")
    print(f"Password stored:  {'Yes' if (cfg.username and creds.has_password(cfg.username)) else 'No'}")
    print(f"Browser:          {cfg.browser_channel} (headless={cfg.headless})")
    print(f"Meal / Mode:      {cfg.meal_type} / {cfg.purchase_mode} (auto_confirmed={cfg.auto_mode_confirmed})")
    print(f"Schedule enabled: {cfg.schedule_enabled} at {cfg.schedule_time} on {', '.join(d.upper() for d in cfg.schedule_days)}")
    print(f"Reminders:        {leads if leads else 'Disabled'} min before (Task wake-up: {trig_time} on {', '.join(d.upper() for d in trig_days)})")
    print(f"Next eligible:    {nxt.isoformat(sep=' ', timespec='minutes') if nxt else 'Disabled'}")
    if rems:
        print(f"Next reminder(s): {', '.join(r.strftime('%Y-%m-%d %H:%M') for r in rems)}")
    print(f"Upcoming {upcoming_meal_date}: {'CANCELLED' if cancelled else 'Active'}")
    print(f"Task Scheduler:   {task.state} (exists={task.exists}, enabled={task.enabled}, next={task.next_run_time})")
    if last:
        print(f"Last execution:   [{last['status']}] {last['started_at']} — {last['message']}")
    else:
        print("Last execution:   None")
    return 0


def _interactive_credentials() -> int:
    cfg = load_config()
    creds = CredentialManager()
    default_user = cfg.username or ""
    prompt = f"Portal email [{default_user}]: " if default_user else "Portal email: "
    username = input(prompt).strip() or default_user
    if not username:
        print("Error: email cannot be empty.", file=sys.stderr)
        return 1
    password = getpass.getpass("Portal password (hidden, saved to Windows Credential Manager): ")
    if not password:
        print("Error: password cannot be empty.", file=sys.stderr)
        return 1
    creds.save_password(username, password)
    cfg.username = username
    save_config(cfg)
    print(f"Credentials stored securely in Windows Credential Manager for {username}.")
    return 0


def _run_reminder_popup(args: argparse.Namespace) -> int:
    from gui.reminder_popup import ReminderPopupApp

    cfg = load_config()
    db = DatabaseManager()
    if args.scheduled_at:
        scheduled_dt = datetime.strptime(args.scheduled_at, "%Y-%m-%dT%H:%M")
    else:
        scheduled_dt = datetime.now() + timedelta(minutes=cfg.reminder_minutes_before)
    meal_date = args.meal_date or compute_target_meal_date(scheduled_dt.date()).isoformat()
    meal_type = args.meal or cfg.meal_type

    app = ReminderPopupApp(
        scheduled_dt=scheduled_dt,
        meal_type=meal_type,
        meal_date=meal_date,
        db=db,
    )
    app.mainloop()
    return 0


def main(argv: list[str] | None = None) -> int:
    ensure_directories()
    configure_logging()
    args = build_parser().parse_args(argv)

    if args.reminder_popup:
        return _run_reminder_popup(args)
    if args.status:
        return _print_status()
    if args.set_credentials:
        return _interactive_credentials()

    if args.cancel_upcoming:
        db = DatabaseManager()
        target_date = compute_target_meal_date().isoformat()
        db.cancel_upcoming_purchase(target_date, reason="Cancelled via CLI.")
        db.log_event("INFO", "cli", "cancelled", f"Cancelled upcoming purchase for {target_date}.")
        print(f"Upcoming meal token purchase for {target_date} has been cancelled.")
        return 0
    if args.resume_upcoming:
        db = DatabaseManager()
        target_date = compute_target_meal_date().isoformat()
        db.clear_upcoming_cancellation(target_date)
        db.log_event("INFO", "cli", "resumed", f"Cleared cancellation for {target_date}.")
        print(f"Cancellation cleared for {target_date}.")
        return 0
    if args.pause_schedule or args.disable_task:
        cfg = load_config()
        cfg.schedule_enabled = False
        save_config(cfg)
        ok, msg = WindowsTaskScheduler().set_enabled(False)
        print(msg)
        return 0 if ok else 1
    if args.resume_schedule or args.enable_task:
        cfg = load_config()
        cfg.schedule_enabled = True
        save_config(cfg)
        ok, msg = WindowsTaskScheduler().register_task(cfg)
        print(msg)
        return 0 if ok else 1
    if args.register_task:
        cfg = load_config()
        ok, msg = WindowsTaskScheduler().register_task(cfg)
        print(msg)
        return 0 if ok else 1
    if args.delete_task:
        cfg = load_config()
        cfg.schedule_enabled = False
        save_config(cfg)
        ok, msg = WindowsTaskScheduler().delete_task()
        print(msg)
        return 0 if ok else 1

    if args.test_reminder:
        cfg = load_config()
        db = DatabaseManager()
        notifier = DesktopNotifier(enabled=True, db=db)
        fake_dt = datetime.now() + timedelta(minutes=cfg.reminder_minutes_before)
        meal_date = compute_target_meal_date(fake_dt.date()).isoformat()
        sent = notifier.send_advance_reminder(
            scheduled_dt=fake_dt,
            meal_type=args.meal or cfg.meal_type,
            meal_date=meal_date,
            lead_minutes=cfg.reminder_minutes_before,
            remaining_minutes=cfg.reminder_minutes_before,
        )
        print(f"Test reminder sent={sent} for {meal_date} ({cfg.reminder_minutes_before}m before {fake_dt.strftime('%H:%M')}).")
        return 0 if sent else 1

    if args.run_scheduled:
        from gui.reminder_popup import spawn_reminder_popup

        db = DatabaseManager()
        creds = CredentialManager()
        initial_cfg = load_config()
        notifier = DesktopNotifier(enabled=initial_cfg.desktop_notifications, db=db)

        def _exec(active_cfg):
            if args.meal:
                active_cfg.meal_type = args.meal
            return run_automation(
                active_cfg,
                db,
                creds,
                notifier=notifier,
                mode_override=args.mode,
                trigger_source="scheduled",
                hold_for_manual_approval=False,
            )

        res = run_scheduled_cycle(
            config_loader=load_config,
            db=db,
            notifier=notifier,
            run_purchase_fn=_exec,
            skip_wait=args.skip_wait,
            show_popup=True,
            popup_launcher=lambda dt, meal, mdate: spawn_reminder_popup(
                scheduled_dt=dt, meal_type=meal, meal_date=mdate
            ),
        )
        print(f"[{res.status}] {res.message}")
        if res.status in _OK_STATUSES:
            return 0
        if res.status == "awaiting_confirmation":
            return 2
        return 1

    if args.dry_run or args.run_now:
        cfg = load_config()
        if args.meal:
            cfg.meal_type = args.meal
        db = DatabaseManager()
        creds = CredentialManager()
        notifier = DesktopNotifier(enabled=cfg.desktop_notifications, db=db)
        trigger = "dry_run" if args.dry_run else "manual"
        mode_override = "dry_run" if args.dry_run else args.mode
        summary = run_automation(
            cfg,
            db,
            creds,
            notifier=notifier,
            mode_override=mode_override,
            trigger_source=trigger,
            hold_for_manual_approval=True,
        )
        print(f"[{summary.status}] {summary.message}")
        if summary.status in _OK_STATUSES:
            return 0
        if summary.status == "awaiting_confirmation":
            return 2
        return 1

    # Default: launch desktop GUI dashboard.
    from gui.dashboard import launch_dashboard

    launch_dashboard()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
