"""Unit tests for DesktopNotifier and WindowsTaskScheduler."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from config.settings import AppConfig
from notifications.notifier import DesktopNotifier
from scheduler.task_scheduler import WindowsTaskScheduler, build_task_xml


def test_desktop_notifier_respects_enabled_and_sanitizes() -> None:
    sent: list[tuple[str, str]] = []

    def fake_sender(title: str, body: str) -> bool:
        sent.append((title, body))
        return True

    n_off = DesktopNotifier(enabled=False, sender=fake_sender)
    assert n_off.notify("success", message="Done") is False
    assert sent == []

    n_on = DesktopNotifier(enabled=True, sender=fake_sender)
    assert n_on.notify("duplicate", message="Already\n  bought  <test>") is True
    assert len(sent) == 1
    assert sent[0][0] == "Duplicate Purchase Prevented"
    assert "\n" not in sent[0][1]
    assert "Already bought <test>" in sent[0][1]

    def crashing_sender(title: str, body: str) -> bool:
        raise RuntimeError("toast service down")

    n_err = DesktopNotifier(enabled=True, sender=crashing_sender)
    assert n_err.notify("login_failed", message="Bad creds") is False


def test_task_xml_is_valid_and_matches_config() -> None:
    cfg = AppConfig(
        meal_type="both",
        schedule_enabled=True,
        schedule_time="19:45",
        schedule_days=["sun", "mon", "wed"],
    )
    xml_text = build_task_xml(
        cfg,
        python_exe=Path(r"C:\venv\Scripts\pythonw.exe"),
        script_path=Path(r"D:\App & Tokens\main.py"),
        working_dir=Path(r"D:\App & Tokens"),
    )
    root = ET.fromstring(xml_text.replace('encoding="UTF-16"', 'encoding="UTF-8"'))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    # With default 10-minute advance reminder, 19:45 purchase wakes Task Scheduler at 19:35.
    assert root.find(".//t:StartBoundary", ns).text == "2026-01-01T19:35:00"
    assert root.find(".//t:Enabled", ns).text == "true"
    assert root.find(".//t:ExecutionTimeLimit", ns).text == "PT60M"
    assert root.find(".//t:DaysOfWeek/t:Sunday", ns) is not None
    assert root.find(".//t:DaysOfWeek/t:Monday", ns) is not None
    assert root.find(".//t:DaysOfWeek/t:Wednesday", ns) is not None
    assert root.find(".//t:DaysOfWeek/t:Friday", ns) is None
    assert root.find(".//t:MultipleInstancesPolicy", ns).text == "IgnoreNew"
    assert root.find(".//t:Exec/t:Command", ns).text == r"C:\venv\Scripts\pythonw.exe"
    assert "--run-scheduled" in root.find(".//t:Exec/t:Arguments", ns).text
    assert root.find(".//t:LogonType", ns).text == "InteractiveToken"


def test_scheduler_commands_and_status_parsing() -> None:
    commands: list[list[str]] = []
    captured_xml: list[str] = []

    def fake_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        commands.append(cmd)
        if "/Create" in cmd:
            xml_idx = cmd.index("/XML") + 1
            captured_xml.append(Path(cmd[xml_idx]).read_text(encoding="utf-16"))
            return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")
        if "/Query" in cmd:
            sample = (
                "TaskName: \\RUETMealTokenAutomation\n"
                "Next Run Time: 28/12/2026 20:00:00\n"
                "Status: Ready\n"
                "Scheduled Task State: Enabled\n"
                "Last Run Time: 27/12/2026 20:00:00\n"
                "Last Result: 0\n"
            )
            return subprocess.CompletedProcess(cmd, 0, sample, "")
        return subprocess.CompletedProcess(cmd, 0, "SUCCESS", "")

    sched = WindowsTaskScheduler(runner=fake_runner)
    cfg = AppConfig(schedule_enabled=True, schedule_time="20:00")

    ok, msg = sched.register_task(cfg)
    assert ok is True
    assert "RUETMealTokenAutomation" in msg
    assert "/Create" in commands[0]
    assert captured_xml and "2026-01-01T19:50:00" in captured_xml[0]

    status = sched.get_status()
    assert status.exists is True
    assert status.enabled is True
    assert status.next_run_time == "28/12/2026 20:00:00"
    assert status.last_result == "0"

    ok_dis, _ = sched.set_enabled(False)
    assert ok_dis is True
    assert "/DISABLE" in commands[2]

    ok_del, _ = sched.delete_task()
    assert ok_del is True
    assert "/Delete" in commands[3]
