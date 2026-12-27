"""Lightweight bottom-right interactive reminder popup for Cancel / Pause actions."""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Callable

import customtkinter as ctk

from config.settings import MEAL_LABELS, PROJECT_ROOT, load_config, save_config
from database.db_manager import DatabaseManager
from scheduler.task_scheduler import WindowsTaskScheduler, resolve_python_executable

logger = logging.getLogger("meal_token_automation.reminder_popup")


class ReminderPopupApp(ctk.CTk):
    """Compact always-on-top card showing live countdown with Cancel and Pause actions."""

    def __init__(
        self,
        *,
        scheduled_dt: datetime,
        meal_type: str,
        meal_date: str,
        db: DatabaseManager | None = None,
        scheduler: WindowsTaskScheduler | None = None,
        config_path: Path | None = None,
        on_action: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.scheduled_dt = scheduled_dt
        self.meal_type = meal_type
        self.meal_date = meal_date
        self.db = db or DatabaseManager()
        self.scheduler = scheduler or WindowsTaskScheduler()
        self._config_path = config_path
        self._on_action = on_action
        self.result_action: str = "dismissed"

        self.title("Upcoming Meal Token Purchase")
        self.attributes("-topmost", True)
        self.resizable(False, False)

        width, height = 390, 232
        self.update_idletasks()
        sx = self.winfo_screenwidth()
        sy = self.winfo_screenheight()
        self.geometry(f"{width}x{height}+{max(0, sx - width - 22)}+{max(0, sy - height - 70)}")

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._dismiss)
        self._tick()

    def _build_ui(self) -> None:
        meal_label = MEAL_LABELS.get(self.meal_type, self.meal_type.title())
        card = ctk.CTkFrame(self, corner_radius=12)
        card.pack(fill="both", expand=True, padx=10, pady=10)

        ctk.CTkLabel(
            card,
            text="Upcoming Meal Token Purchase",
            font=ctk.CTkFont(size=16, weight="bold"),
        ).pack(anchor="w", padx=16, pady=(14, 4))

        details = (
            f"Scheduled Time:  {self.scheduled_dt.strftime('%H:%M')}  ({self.scheduled_dt.strftime('%d %b %Y')})\n"
            f"Selected Meal:   {meal_label}\n"
            f"Purchase Date:   {self.meal_date}"
        )
        ctk.CTkLabel(
            card,
            text=details,
            justify="left",
            font=ctk.CTkFont(size=13),
        ).pack(anchor="w", padx=16, pady=(2, 6))

        self.countdown_lbl = ctk.CTkLabel(
            card,
            text="Remaining: --:--",
            font=ctk.CTkFont(size=14, weight="bold"),
            text_color=("#1f6feb", "#58a6ff"),
        )
        self.countdown_lbl.pack(anchor="w", padx=16, pady=(0, 12))

        btns = ctk.CTkFrame(card, fg_color="transparent")
        btns.pack(fill="x", padx=14, pady=(0, 12))

        ctk.CTkButton(
            btns,
            text="Cancel Purchase",
            width=124,
            fg_color="#c62828",
            hover_color="#a31f1f",
            command=self._cancel_purchase,
        ).pack(side="left", padx=3)

        ctk.CTkButton(
            btns,
            text="Pause Schedule",
            width=118,
            fg_color="#b45309",
            hover_color="#92400e",
            command=self._pause_schedule,
        ).pack(side="left", padx=3)

        ctk.CTkButton(
            btns,
            text="Hide",
            width=82,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._dismiss,
        ).pack(side="right", padx=3)

    def _tick(self) -> None:
        if self.db.is_purchase_cancelled(self.meal_date):
            self.result_action = "cancelled"
            self.destroy()
            return
        remaining = int((self.scheduled_dt - datetime.now()).total_seconds())
        if remaining <= 0:
            self.result_action = "timeout"
            self.destroy()
            return
        mins, secs = divmod(remaining, 60)
        self.countdown_lbl.configure(text=f"Remaining: {mins:02d}:{secs:02d}")
        self.after(1000, self._tick)

    def _cancel_purchase(self) -> None:
        self.result_action = "cancelled"
        self.db.cancel_upcoming_purchase(
            self.meal_date,
            reason="Cancelled from advance reminder popup.",
        )
        self.db.log_event(
            "INFO",
            "reminder_popup",
            "cancelled",
            f"Upcoming purchase for {self.meal_date} cancelled from reminder popup.",
        )
        if self._on_action:
            self._on_action("cancelled")
        self.destroy()

    def _pause_schedule(self) -> None:
        self.result_action = "paused"
        cfg = load_config(self._config_path) if self._config_path else load_config()
        cfg.schedule_enabled = False
        if self._config_path:
            save_config(cfg, self._config_path)
        else:
            save_config(cfg)
        self.scheduler.set_enabled(False)
        self.db.log_event(
            "INFO",
            "reminder_popup",
            "paused",
            "Daily meal-token schedule paused from reminder popup.",
        )
        if self._on_action:
            self._on_action("paused")
        self.destroy()

    def _dismiss(self) -> None:
        self.result_action = "dismissed"
        self.destroy()


def spawn_reminder_popup(
    *,
    scheduled_dt: datetime,
    meal_type: str,
    meal_date: str,
    project_root: Path = PROJECT_ROOT,
) -> subprocess.Popen[bytes] | None:
    """Launch the interactive reminder popup in a detached child process."""
    try:
        exe = resolve_python_executable(project_root)
        script = project_root / "main.py"
        cmd = [
            str(exe),
            str(script),
            "--reminder-popup",
            "--scheduled-at",
            scheduled_dt.strftime("%Y-%m-%dT%H:%M"),
            "--meal",
            meal_type,
            "--meal-date",
            meal_date,
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.Popen(
            cmd,
            cwd=str(project_root),
            creationflags=creationflags,
        )
    except Exception as exc:
        logger.warning("Could not launch reminder popup: %s", exc)
        return None
