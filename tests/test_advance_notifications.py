"""Tests for Section 10 advance purchase notifications, deduplication, cancellation, and popup."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import main as app_main
from config.settings import (
    AppConfig,
    ConfigValidationError,
    compute_reminder_lead_minutes,
    compute_trigger_time_and_days,
    next_reminder_datetimes,
)
from database.db_manager import DatabaseManager
from gui.reminder_popup import ReminderPopupApp
from notifications.notifier import DesktopNotifier, format_advance_reminder_message
from scheduler.task_scheduler import build_task_xml, run_scheduled_cycle


def test_reminder_config_validation_and_dedupe() -> None:
    cfg = AppConfig()
    assert cfg.advance_notifications_enabled is True
    assert cfg.reminder_minutes_before == 10
    assert compute_reminder_lead_minutes(cfg) == [10]

    cfg.reminder_minutes_before = 15
    cfg.second_reminder_5min = True
    assert compute_reminder_lead_minutes(cfg) == [15, 5]

    cfg.reminder_minutes_before = 5
    cfg.second_reminder_5min = True
    assert compute_reminder_lead_minutes(cfg) == [5]  # no duplicate 5m

    cfg.advance_notifications_enabled = False
    assert compute_reminder_lead_minutes(cfg) == []

    # Any custom interval from 1 to 1440 minutes is now allowed.
    for good in (1, 7, 20, 50, 120, 1440):
        cfg_ok = AppConfig(reminder_minutes_before=good, second_reminder_5min=True)
        cfg_ok.validate()
        expected = sorted({good, 5}, reverse=True)
        assert compute_reminder_lead_minutes(cfg_ok) == expected

    # Verify Task Scheduler ExecutionTimeLimit scales past custom large lead times (e.g. 50m -> PT80M).
    xml_50 = build_task_xml(
        AppConfig(schedule_enabled=True, schedule_time="22:00", reminder_minutes_before=50),
        python_exe=Path(r"C:\venv\Scripts\pythonw.exe"),
        script_path=Path(r"D:\app\main.py"),
        working_dir=Path(r"D:\app"),
    )
    root_50 = ET.fromstring(xml_50.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root_50.find(".//t:StartBoundary", ns).text == "2026-01-01T21:10:00"
    assert root_50.find(".//t:ExecutionTimeLimit", ns).text == "PT80M"

    for bad in (0, -5, 1441, True):
        with pytest.raises(ConfigValidationError, match="reminder_minutes_before"):
            AppConfig(reminder_minutes_before=bad).validate()  # type: ignore[arg-type]


def test_midnight_wrap_trigger_time_and_xml() -> None:
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="00:05",
        schedule_days=["mon", "wed"],
        reminder_minutes_before=15,
    )
    trig_time, trig_days = compute_trigger_time_and_days(cfg)
    assert trig_time == "23:50"
    assert trig_days == ["sun", "tue"]

    xml_text = build_task_xml(
        cfg,
        python_exe=Path(r"C:\venv\Scripts\pythonw.exe"),
        script_path=Path(r"D:\app\main.py"),
        working_dir=Path(r"D:\app"),
    )
    root = ET.fromstring(xml_text.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:StartBoundary", ns).text == "2026-01-01T23:50:00"
    assert root.find(".//t:DaysOfWeek/t:Sunday", ns) is not None
    assert root.find(".//t:DaysOfWeek/t:Tuesday", ns) is not None
    assert root.find(".//t:ExecutionTimeLimit", ns).text == "PT60M"

    rems = next_reminder_datetimes(cfg, datetime(2026, 12, 27, 12, 0))
    assert rems == [datetime(2026, 12, 27, 23, 50)]


def test_advance_reminder_formatting_and_sqlite_deduplication() -> None:
    title, body = format_advance_reminder_message(
        scheduled_time="20:00",
        meal_type="both",
        meal_date="2026-12-28",
        remaining_minutes=10,
    )
    assert "10 minutes" in title
    assert "20:00" in body
    assert "Lunch & Dinner" in body
    assert "2026-12-28" in body
    assert "10 minutes" in body

    sent: list[tuple[str, str]] = []
    db = DatabaseManager(":memory:")
    notifier = DesktopNotifier(
        enabled=True,
        sender=lambda t, m: (sent.append((t, m)), True)[1],
        db=db,
    )
    sched_dt = datetime(2026, 12, 27, 20, 0)
    assert notifier.send_advance_reminder(
        scheduled_dt=sched_dt,
        meal_type="lunch",
        meal_date="2026-12-28",
        lead_minutes=10,
        remaining_minutes=10,
    ) is True
    # Duplicate call MUST be suppressed by SQLite unique dedupe_key.
    assert notifier.send_advance_reminder(
        scheduled_dt=sched_dt,
        meal_type="lunch",
        meal_date="2026-12-28",
        lead_minutes=10,
        remaining_minutes=9.9,
    ) is False
    assert len(sent) == 1
    history = db.get_notification_history()
    assert len(history) == 1
    assert history[0]["event_type"] == "reminder_10m"
    assert history[0]["delivered"] == 1
    db.close()


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> bool:
        self.current += timedelta(seconds=seconds)
        return False


def test_scheduled_cycle_sends_15m_and_5m_reminders_then_executes() -> None:
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="20:00",
        reminder_minutes_before=15,
        second_reminder_5min=True,
        meal_type="dinner",
    )
    db = DatabaseManager(":memory:")
    sent: list[tuple[str, str]] = []
    notifier = DesktopNotifier(
        enabled=True,
        sender=lambda t, m: (sent.append((t, m)), True)[1],
        db=db,
    )
    clock = FakeClock(datetime(2026, 12, 27, 19, 45))
    popups: list[tuple[datetime, str, str]] = []
    executed = 0

    def fake_run(_cfg: AppConfig):
        nonlocal executed
        executed += 1
        notifier.notify("success", message="Purchased Dinner for 2026-12-28.")

        class Res:
            status = "success"
            message = "Purchased Dinner."

        return Res()

    result = run_scheduled_cycle(
        config_loader=lambda: cfg,
        db=db,
        notifier=notifier,
        run_purchase_fn=fake_run,
        poll_interval_seconds=60.0,
        clock=clock.now,
        sleeper=clock.sleep,
        popup_launcher=lambda dt, meal, mdate: popups.append((dt, meal, mdate)),
    )
    assert result.status == "success"
    assert result.reminders_sent == 2
    assert executed == 1
    assert len(popups) == 1
    assert len(sent) == 3  # 15m + 5m + post-execution result
    assert "15 minutes" in sent[0][0]
    assert "5 minutes" in sent[1][0]
    assert "Purchased Dinner" in sent[2][1]
    assert len(db.get_notification_history()) == 3
    db.close()


def test_scheduled_cycle_honors_cancel_pause_and_late_wakeup() -> None:
    # 1. Cancelled externally after reminder -> skips purchase!
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="20:00",
        reminder_minutes_before=10,
    )
    db = DatabaseManager(":memory:")
    sent: list[tuple[str, str]] = []
    notifier = DesktopNotifier(
        enabled=True,
        sender=lambda t, m: (sent.append((t, m)), True)[1],
        db=db,
    )
    clock = FakeClock(datetime(2026, 12, 27, 19, 50))
    ran = False

    def sleep_and_cancel(sec: float) -> bool:
        db.cancel_upcoming_purchase("2026-12-28", "Not hungry tomorrow")
        clock.current += timedelta(seconds=sec)
        return False

    res_cancel = run_scheduled_cycle(
        config_loader=lambda: cfg,
        db=db,
        notifier=notifier,
        run_purchase_fn=lambda _c: (_ for _ in ()).throw(AssertionError("Must not run")),
        poll_interval_seconds=60.0,
        clock=clock.now,
        sleeper=sleep_and_cancel,
        show_popup=False,
    )
    assert res_cancel.status == "cancelled"
    assert ran is False

    # 2. Paused mid-wait -> skips purchase!
    db.clear_upcoming_cancellation("2026-12-28")
    clock2 = FakeClock(datetime(2026, 12, 27, 19, 55))

    def sleep_and_pause(sec: float) -> bool:
        cfg.schedule_enabled = False
        clock2.current += timedelta(seconds=sec)
        return False

    res_pause = run_scheduled_cycle(
        config_loader=lambda: cfg,
        db=db,
        notifier=notifier,
        run_purchase_fn=lambda _c: (_ for _ in ()).throw(AssertionError("Must not run")),
        poll_interval_seconds=60.0,
        clock=clock2.now,
        sleeper=sleep_and_pause,
        show_popup=False,
    )
    assert res_pause.status == "paused"

    # 3. Late wakeup at T - 3m with [15, 5] enabled -> sends ONLY 1 honest reminder!
    cfg_late = AppConfig(
        schedule_enabled=True,
        schedule_time="20:00",
        reminder_minutes_before=15,
        second_reminder_5min=True,
    )
    db_late = DatabaseManager(":memory:")
    sent_late: list[tuple[str, str]] = []
    notifier_late = DesktopNotifier(
        enabled=True,
        sender=lambda t, m: (sent_late.append((t, m)), True)[1],
        db=db_late,
    )
    clock3 = FakeClock(datetime(2026, 12, 27, 19, 57))
    res_late = run_scheduled_cycle(
        config_loader=lambda: cfg_late,
        db=db_late,
        notifier=notifier_late,
        run_purchase_fn=lambda _c: type("R", (), {"status": "dry_run_ok", "message": "ok"})(),
        poll_interval_seconds=60.0,
        clock=clock3.now,
        sleeper=clock3.sleep,
        show_popup=False,
    )
    assert res_late.status == "dry_run_ok"
    assert res_late.reminders_sent == 1
    assert "3 minutes" in sent_late[0][0]
    db.close()
    db_late.close()


def test_scheduled_cycle_skips_holiday_without_reminders() -> None:
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="20:00",
        skip_holidays=True,
        holiday_check_target="meal_date",
        holidays=["2026-12-28"],
    )
    db = DatabaseManager(":memory:")
    sent: list[tuple[str, str]] = []
    notifier = DesktopNotifier(
        enabled=True,
        sender=lambda t, m: (sent.append((t, m)), True)[1],
        db=db,
    )
    res = run_scheduled_cycle(
        config_loader=lambda: cfg,
        db=db,
        notifier=notifier,
        run_purchase_fn=lambda _c: (_ for _ in ()).throw(AssertionError("Must not run")),
        clock=lambda: datetime(2026, 12, 27, 19, 50),
        show_popup=False,
    )
    assert res.status == "skipped_holiday"
    assert sent == []
    db.close()


def test_reminder_popup_constructs_and_cli_flags_parse(tmp_path: Path) -> None:
    import subprocess
    import sys

    args = app_main.build_parser().parse_args(["--cancel-upcoming"])
    assert args.cancel_upcoming is True
    args2 = app_main.build_parser().parse_args(["--test-reminder"])
    assert args2.test_reminder is True

    # Run CTk() in an isolated subprocess so Tk handles do not collide across tests.
    script = f"""
from datetime import datetime, timedelta
from pathlib import Path
from database.db_manager import DatabaseManager
from gui.reminder_popup import ReminderPopupApp

db = DatabaseManager(Path(r"{tmp_path / 'pop.db'}"))
pop = ReminderPopupApp(
    scheduled_dt=datetime.now() + timedelta(minutes=10),
    meal_type="lunch",
    meal_date="2026-12-28",
    db=db,
    config_path=Path(r"{tmp_path / 'cfg.json'}"),
)
pop.update_idletasks()
assert pop.title() == "Upcoming Meal Token Purchase"
pop.destroy()
"""
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, res.stderr or res.stdout
