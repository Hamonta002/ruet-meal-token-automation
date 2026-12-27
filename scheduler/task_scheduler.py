"""Windows Task Scheduler integration and advance-reminder scheduled execution cycle."""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as dt_time
from pathlib import Path
from typing import Callable
from xml.sax.saxutils import escape

from config.settings import (
    AppConfig,
    PROJECT_ROOT,
    compute_reminder_lead_minutes,
    compute_target_meal_date,
    compute_trigger_time_and_days,
    should_run_on_date,
)
from database.db_manager import DatabaseManager
from notifications.notifier import DesktopNotifier

logger = logging.getLogger("meal_token_automation.scheduler")

DEFAULT_TASK_NAME = "RUETMealTokenAutomation"

_DAY_TO_XML_TAG: dict[str, str] = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
    "sat": "Saturday",
    "sun": "Sunday",
}

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]
ClockFn = Callable[[], datetime]
SleepFn = Callable[[float], bool]
ConfigLoaderFn = Callable[[], AppConfig]
PopupLauncherFn = Callable[[datetime, str, str], object]


@dataclass
class TaskStatus:
    """Status snapshot returned from Windows Task Scheduler."""

    exists: bool
    task_name: str
    enabled: bool = False
    state: str = "Not Registered"
    next_run_time: str = "N/A"
    last_run_time: str = "N/A"
    last_result: str = "N/A"
    error: str | None = None


@dataclass
class ScheduledCycleResult:
    """Outcome summary of the advance-reminder + scheduled-purchase cycle."""

    status: str
    message: str
    reminders_sent: int = 0
    execution_status: str | None = None


def resolve_python_executable(project_root: Path = PROJECT_ROOT) -> Path:
    """Prefer venv pythonw.exe (no console flash) and fall back to python.exe."""
    scripts_dir = project_root / ".venv" / "Scripts"
    pythonw = scripts_dir / "pythonw.exe"
    if pythonw.exists():
        return pythonw
    python_exe = scripts_dir / "python.exe"
    if python_exe.exists():
        return python_exe
    import sys

    return Path(sys.executable)


def build_task_xml(
    config: AppConfig,
    *,
    python_exe: Path | None = None,
    script_path: Path | None = None,
    working_dir: Path | None = None,
) -> str:
    """Generate a Windows Task Scheduler 1.2 XML definition shifted by reminder lead time."""
    config.validate()
    exe = python_exe or resolve_python_executable()
    script = script_path or (PROJECT_ROOT / "main.py")
    cwd = working_dir or PROJECT_ROOT

    trigger_time, trigger_days = compute_trigger_time_and_days(config)
    days_xml = "\n          ".join(
        f"<{_DAY_TO_XML_TAG[day]} />"
        for day in trigger_days
        if day in _DAY_TO_XML_TAG
    )
    if not days_xml:
        raise ValueError("At least one valid weekday is required to build a scheduled task.")

    enabled_str = "true" if config.schedule_enabled else "false"
    # Anchor StartBoundary at a valid local date with reminder-adjusted HH:MM.
    start_boundary = f"2026-01-01T{trigger_time}:00"
    arguments = f'"{script}" --run-scheduled'
    leads = compute_reminder_lead_minutes(config)
    max_lead = max(leads) if leads else 0
    exec_limit_minutes = max(60, max_lead + 30)
    lead_note = (
        f"lead {max_lead}m before {config.schedule_time}"
        if leads
        else f"at {config.schedule_time}"
    )

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Automated RUET Student Portal meal token purchase ({escape(config.meal_type)}, {escape(config.purchase_mode)}, {escape(lead_note)}).</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{escape(start_boundary)}</StartBoundary>
      <Enabled>{enabled_str}</Enabled>
      <ScheduleByWeek>
        <DaysOfWeek>
          {days_xml}
        </DaysOfWeek>
        <WeeksInterval>1</WeeksInterval>
      </ScheduleByWeek>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>{enabled_str}</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT{exec_limit_minutes}M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(exe))}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(str(cwd))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=20,
        creationflags=creationflags,
    )


def _parse_schtasks_list(output: str, task_name: str) -> TaskStatus:
    fields: dict[str, str] = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        clean_key = key.strip().lower()
        clean_val = val.strip()
        if clean_key and clean_key not in fields:
            fields[clean_key] = clean_val

    state = fields.get("status", fields.get("scheduled task state", "Unknown"))
    enabled = "enabled" in fields.get("scheduled task state", "").lower() or state.lower() in (
        "ready",
        "running",
    )
    if "disabled" in state.lower() or "disabled" in fields.get("scheduled task state", "").lower():
        enabled = False

    return TaskStatus(
        exists=True,
        task_name=task_name,
        enabled=enabled,
        state=state,
        next_run_time=fields.get("next run time", "N/A"),
        last_run_time=fields.get("last run time", "N/A"),
        last_result=fields.get("last result", "N/A"),
    )


def _scheduled_datetime_for_run(now: datetime, schedule_time: str) -> datetime:
    """Resolve today's (or next day's across midnight wrap) scheduled target timestamp."""
    hour_str, minute_str = schedule_time.split(":")
    target_t = dt_time(hour=int(hour_str), minute=int(minute_str))
    candidate = datetime.combine(now.date(), target_t)
    # If task triggered before midnight (e.g. 23:50) for a 00:05 purchase, target tomorrow!
    if (now - candidate).total_seconds() > 6 * 3600:
        from datetime import timedelta

        candidate += timedelta(days=1)
    return candidate


def _terminate_popup(popup_proc: object) -> None:
    if popup_proc is None:
        return
    try:
        poll = getattr(popup_proc, "poll", None)
        terminate = getattr(popup_proc, "terminate", None)
        if callable(poll) and callable(terminate) and poll() is None:
            terminate()
    except Exception:
        pass


def run_scheduled_cycle(
    *,
    config_loader: ConfigLoaderFn,
    db: DatabaseManager,
    notifier: DesktopNotifier,
    run_purchase_fn: Callable[[AppConfig], object],
    stop_event: threading.Event | None = None,
    skip_wait: bool = False,
    show_popup: bool = True,
    poll_interval_seconds: float = 1.0,
    clock: ClockFn | None = None,
    sleeper: SleepFn | None = None,
    popup_launcher: PopupLauncherFn | None = None,
) -> ScheduledCycleResult:
    """Coordinate advance desktop reminders, cancellation/pause checks, and purchase execution.

    Re-reads config and SQLite override flags continuously until the exact scheduled
    purchase timestamp, guaranteeing zero duplicate reminders and respecting cancellations.
    """
    now_fn = clock or datetime.now

    def _sleep(sec: float) -> bool:
        if sleeper is not None:
            return sleeper(sec)
        if stop_event is not None:
            return stop_event.wait(timeout=sec)
        time.sleep(sec)
        return False

    cfg = config_loader()
    if not cfg.schedule_enabled:
        msg = "Scheduled run skipped: schedule is disabled/paused."
        logger.info(msg)
        db.log_event("INFO", "scheduler", "skipped_schedule", msg)
        return ScheduledCycleResult(status="paused", message=msg)

    start_now = now_fn()
    scheduled_dt = _scheduled_datetime_for_run(start_now, cfg.schedule_time)
    run_date = scheduled_dt.date()
    target_meal_date = compute_target_meal_date(run_date)
    meal_date_iso = target_meal_date.isoformat()

    eligible, reason = should_run_on_date(cfg, run_date)
    if not eligible:
        status = "skipped_holiday" if "holiday" in reason.lower() else "skipped_schedule"
        logger.info("Scheduled cycle skipped before reminders: %s", reason)
        db.log_event("INFO", "scheduler", status, reason)
        return ScheduledCycleResult(status=status, message=reason)

    if db.is_purchase_cancelled(meal_date_iso):
        msg = f"Scheduled run skipped: upcoming purchase for {meal_date_iso} was cancelled."
        logger.info(msg)
        db.log_event("INFO", "scheduler", "cancelled", msg)
        return ScheduledCycleResult(status="cancelled", message=msg)

    if db.has_active_purchase(meal_date_iso):
        msg = f"Scheduled run skipped: meal token for {meal_date_iso} is already purchased/reserved."
        logger.info(msg)
        db.log_event("INFO", "scheduler", "skipped_duplicate", msg)
        return ScheduledCycleResult(status="skipped_duplicate", message=msg)

    lead_minutes = compute_reminder_lead_minutes(cfg)
    fired_leads: set[int] = set()
    reminders_sent = 0
    popup_proc: object = None
    popup_started = False

    if not skip_wait and lead_minutes:
        while True:
            if stop_event is not None and stop_event.is_set():
                _terminate_popup(popup_proc)
                return ScheduledCycleResult(
                    status="cancelled",
                    message="Scheduled wait cancelled by stop signal.",
                    reminders_sent=reminders_sent,
                )

            cfg = config_loader()
            notifier.enabled = cfg.desktop_notifications
            if not cfg.schedule_enabled:
                _terminate_popup(popup_proc)
                msg = f"Scheduled purchase for {meal_date_iso} aborted because schedule was paused."
                logger.info(msg)
                db.log_event("INFO", "scheduler", "paused", msg)
                notifier.notify(
                    "paused",
                    message=f"Schedule paused. Purchase for {meal_date_iso} will not run.",
                    meal_date=meal_date_iso,
                    scheduled_for=scheduled_dt.strftime("%Y-%m-%d %H:%M"),
                    dedupe_key=f"paused:{meal_date_iso}:{scheduled_dt.strftime('%H:%M')}",
                )
                return ScheduledCycleResult(
                    status="paused", message=msg, reminders_sent=reminders_sent
                )

            if db.is_purchase_cancelled(meal_date_iso):
                _terminate_popup(popup_proc)
                msg = f"Upcoming purchase for {meal_date_iso} was cancelled before scheduled time."
                logger.info(msg)
                db.log_event("INFO", "scheduler", "cancelled", msg)
                notifier.notify(
                    "cancelled",
                    message=f"Cancelled upcoming meal purchase for {meal_date_iso} ({cfg.schedule_time}).",
                    meal_date=meal_date_iso,
                    scheduled_for=scheduled_dt.strftime("%Y-%m-%d %H:%M"),
                    dedupe_key=f"cancelled:{meal_date_iso}:{scheduled_dt.strftime('%H:%M')}",
                )
                return ScheduledCycleResult(
                    status="cancelled", message=msg, reminders_sent=reminders_sent
                )

            if db.has_active_purchase(meal_date_iso):
                _terminate_popup(popup_proc)
                msg = f"Stopped reminders: meal token for {meal_date_iso} is already purchased."
                logger.info(msg)
                return ScheduledCycleResult(
                    status="skipped_duplicate", message=msg, reminders_sent=reminders_sent
                )

            # Recompute scheduled target in case user changed schedule_time mid-wait.
            scheduled_dt = _scheduled_datetime_for_run(start_now, cfg.schedule_time)
            now = now_fn()
            remaining_sec = (scheduled_dt - now).total_seconds()
            if remaining_sec <= 0:
                break

            remaining_min = remaining_sec / 60.0
            active_leads = compute_reminder_lead_minutes(cfg)
            due_leads = [
                lead for lead in active_leads if lead not in fired_leads and remaining_min <= lead + 0.02
            ]
            if due_leads:
                # If waking late past multiple reminder thresholds, send ONLY the closest one
                # so the user never receives duplicate back-to-back reminder toasts.
                closest_lead = min(due_leads)
                for skipped in due_leads:
                    fired_leads.add(skipped)
                sent = notifier.send_advance_reminder(
                    scheduled_dt=scheduled_dt,
                    meal_type=cfg.meal_type,
                    meal_date=meal_date_iso,
                    lead_minutes=closest_lead,
                    remaining_minutes=remaining_min,
                )
                if sent:
                    reminders_sent += 1
                if show_popup and not popup_started and popup_launcher is not None:
                    popup_proc = popup_launcher(scheduled_dt, cfg.meal_type, meal_date_iso)
                    popup_started = True

            # Wait up to the next poll tick without overshooting scheduled_dt.
            wait_sec = min(poll_interval_seconds, max(0.05, remaining_sec))
            if _sleep(wait_sec):
                _terminate_popup(popup_proc)
                return ScheduledCycleResult(
                    status="cancelled",
                    message="Scheduled wait interrupted.",
                    reminders_sent=reminders_sent,
                )

    _terminate_popup(popup_proc)

    # Final safety gate right at execution time.
    cfg = config_loader()
    notifier.enabled = cfg.desktop_notifications
    if not cfg.schedule_enabled:
        msg = f"Purchase skipped at {cfg.schedule_time}: schedule was disabled."
        db.log_event("INFO", "scheduler", "paused", msg)
        return ScheduledCycleResult(status="paused", message=msg, reminders_sent=reminders_sent)
    if db.is_purchase_cancelled(meal_date_iso):
        msg = f"Purchase skipped at {cfg.schedule_time}: cancelled for {meal_date_iso}."
        db.log_event("INFO", "scheduler", "cancelled", msg)
        return ScheduledCycleResult(status="cancelled", message=msg, reminders_sent=reminders_sent)

    eligible_now, reason_now = should_run_on_date(cfg, scheduled_dt.date())
    if not eligible_now:
        status = "skipped_holiday" if "holiday" in reason_now.lower() else "skipped_schedule"
        db.log_event("INFO", "scheduler", status, reason_now)
        return ScheduledCycleResult(status=status, message=reason_now, reminders_sent=reminders_sent)

    summary = run_purchase_fn(cfg)
    exec_status = getattr(summary, "status", "completed")
    exec_message = getattr(summary, "message", "Scheduled purchase cycle finished.")
    return ScheduledCycleResult(
        status=exec_status,
        message=exec_message,
        reminders_sent=reminders_sent,
        execution_status=exec_status,
    )


class WindowsTaskScheduler:
    """Manages registering, enabling, disabling, deleting, and querying the daily task."""

    def __init__(
        self,
        task_name: str = DEFAULT_TASK_NAME,
        runner: CommandRunner | None = None,
    ) -> None:
        self.task_name = task_name
        self._runner = runner or _default_runner

    def register_task(
        self,
        config: AppConfig,
        *,
        python_exe: Path | None = None,
        script_path: Path | None = None,
        working_dir: Path | None = None,
    ) -> tuple[bool, str]:
        """Create or update the Windows scheduled task from `config`."""
        xml_content = build_task_xml(
            config,
            python_exe=python_exe,
            script_path=script_path,
            working_dir=working_dir,
        )
        trigger_time, trigger_days = compute_trigger_time_and_days(config)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix="ruet_mta_", suffix=".xml")
            with os.fdopen(fd, "w", encoding="utf-16") as fh:
                fh.write(xml_content)

            cmd = [
                "schtasks",
                "/Create",
                "/TN",
                self.task_name,
                "/XML",
                tmp_path,
                "/F",
            ]
            res = self._runner(cmd)
            if res.returncode == 0:
                leads = compute_reminder_lead_minutes(config)
                lead_info = (
                    f"reminder wake-up {trigger_time} ({'/'.join(str(m) + 'm' for m in leads)} before {config.schedule_time})"
                    if leads
                    else f"at {config.schedule_time}"
                )
                msg = (
                    f"Scheduled task '{self.task_name}' registered "
                    f"({lead_info}, trigger days: {', '.join(d.upper() for d in trigger_days)}, "
                    f"enabled={config.schedule_enabled})."
                )
                logger.info(msg)
                return True, msg
            err = (res.stderr or res.stdout or "").strip() or f"Exit code {res.returncode}"
            logger.error("Failed to register scheduled task: %s", err)
            return False, f"Task Scheduler registration failed: {err}"
        except Exception as exc:
            logger.exception("Error registering scheduled task")
            return False, f"Task Scheduler error: {exc}"
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def set_enabled(self, enabled: bool) -> tuple[bool, str]:
        """Enable or disable an existing scheduled task."""
        flag = "/ENABLE" if enabled else "/DISABLE"
        cmd = ["schtasks", "/Change", "/TN", self.task_name, flag]
        res = self._runner(cmd)
        if res.returncode == 0:
            state = "enabled" if enabled else "disabled"
            return True, f"Scheduled task '{self.task_name}' {state}."
        err = (res.stderr or res.stdout or "").strip() or f"Exit code {res.returncode}"
        return False, f"Failed to update task state: {err}"

    def delete_task(self) -> tuple[bool, str]:
        """Remove the scheduled task if registered."""
        cmd = ["schtasks", "/Delete", "/TN", self.task_name, "/F"]
        res = self._runner(cmd)
        if res.returncode == 0:
            return True, f"Scheduled task '{self.task_name}' removed."
        err = (res.stderr or res.stdout or "").strip() or f"Exit code {res.returncode}"
        return False, f"Could not remove scheduled task: {err}"

    def get_status(self) -> TaskStatus:
        """Query Windows Task Scheduler for task presence, enabled state, and run times."""
        cmd = ["schtasks", "/Query", "/TN", self.task_name, "/FO", "LIST", "/V"]
        try:
            res = self._runner(cmd)
        except Exception as exc:
            return TaskStatus(
                exists=False,
                task_name=self.task_name,
                error=str(exc),
            )
        if res.returncode != 0:
            return TaskStatus(
                exists=False,
                task_name=self.task_name,
                state="Not Registered",
            )
        return _parse_schtasks_list(res.stdout or "", self.task_name)
