"""Smoke tests for CLI argument parsing and CustomTkinter dashboard construction."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import main as app_main
from config.settings import AppConfig
from database.db_manager import DatabaseManager
from gui.dashboard import DashboardApp, _parse_holidays_text
from scheduler.task_scheduler import TaskStatus, WindowsTaskScheduler


class StubScheduler(WindowsTaskScheduler):
    def __init__(self) -> None:
        super().__init__()

    def get_status(self) -> TaskStatus:
        return TaskStatus(exists=False, task_name="RUETMealTokenAutomation")


class FakeCreds:
    def has_password(self, username: str) -> bool:
        return False

    def get_password(self, username: str) -> str | None:
        return None


def test_parse_holidays_text() -> None:
    assert _parse_holidays_text("2026-12-28, 2026-12-29\n2026-12-28\n  ") == [
        "2026-12-28",
        "2026-12-29",
    ]


def test_cli_parser_and_status(capsys) -> None:
    args = app_main.build_parser().parse_args(["--dry-run", "--meal", "both"])
    assert args.dry_run is True
    assert args.meal == "both"

    with (
        patch("main.WindowsTaskScheduler", StubScheduler),
        patch("main.CredentialManager", FakeCreds),
        patch("main.load_config", lambda: AppConfig()),
    ):
        rc = app_main.main(["--status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "RUET Meal Token Automation Status" in out


def test_dashboard_constructs_and_closes_cleanly(tmp_path: Path) -> None:
    import subprocess
    import sys

    # Run CTk() in an isolated subprocess so Tk handles do not collide across tests.
    script = f"""
from pathlib import Path
from config.settings import AppConfig
from database.db_manager import DatabaseManager
from gui.dashboard import DashboardApp
from scheduler.task_scheduler import TaskStatus, WindowsTaskScheduler

class StubScheduler(WindowsTaskScheduler):
    def get_status(self) -> TaskStatus:
        return TaskStatus(exists=False, task_name="RUETMealTokenAutomation")

class FakeCreds:
    def has_password(self, username: str) -> bool:
        return False
    def get_password(self, username: str) -> str | None:
        return None

db = DatabaseManager(Path(r"{tmp_path / 'gui_test.db'}"))
app = DashboardApp(
    config_path=Path(r"{tmp_path / 'local_settings.json'}"),
    db=db,
    credential_manager=FakeCreds(),
    scheduler=StubScheduler(),
)
app.update_idletasks()
assert app.title() == "RUET Meal Token Automation"
assert app.start_btn.cget("text") == "Start Automation"
assert app.dry_run_btn.cget("text") == "Dry-Run"
assert app.cancel_upcoming_btn is not None
assert app.reminder_menu.get() == "10"
app.destroy()
"""
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert res.returncode == 0, res.stderr or res.stdout
