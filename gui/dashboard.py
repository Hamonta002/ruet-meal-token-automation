"""Modern CustomTkinter desktop control panel for RUET Meal Token Automation."""

from __future__ import annotations

import logging
import os
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

import customtkinter as ctk

from automation.browser import clear_storage_state
from automation.purchase import ExecutionSummary, run_automation
from config.settings import (
    AppConfig,
    ConfigValidationError,
    CredentialError,
    CredentialManager,
    DEFAULT_LOG_PATH,
    DEFAULT_STORAGE_STATE_PATH,
    LOGS_DIR,
    MEAL_LABELS,
    SCREENSHOTS_DIR,
    VALID_BROWSER_CHANNELS,
    VALID_MEAL_TYPES,
    VALID_REMINDER_INTERVALS,
    VALID_WEEKDAYS,
    compute_reminder_lead_minutes,
    compute_target_meal_date,
    load_config,
    next_reminder_datetimes,
    next_scheduled_datetime,
    save_config,
)
from database.db_manager import DatabaseManager
from notifications.notifier import DesktopNotifier
from scheduler.task_scheduler import WindowsTaskScheduler

logger = logging.getLogger("meal_token_automation.gui")

WEEKDAY_LABELS: dict[str, str] = {
    "mon": "Mon",
    "tue": "Tue",
    "wed": "Wed",
    "thu": "Thu",
    "fri": "Fri",
    "sat": "Sat",
    "sun": "Sun",
}

MODE_DISPLAY_TO_KEY: dict[str, str] = {
    "Semi-Automatic (Default)": "semi_auto",
    "Fully Automatic (Opt-In)": "auto",
}
MODE_KEY_TO_DISPLAY: dict[str, str] = {v: k for k, v in MODE_DISPLAY_TO_KEY.items()}

MEAL_DISPLAY_TO_KEY: dict[str, str] = {
    "Lunch": "lunch",
    "Dinner": "dinner",
    "Lunch & Dinner": "both",
}
MEAL_KEY_TO_DISPLAY: dict[str, str] = {v: k for k, v in MEAL_DISPLAY_TO_KEY.items()}


def _open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]


def _parse_holidays_text(raw: str) -> list[str]:
    tokens = [part.strip() for chunk in raw.splitlines() for part in chunk.split(",")]
    return sorted({t for t in tokens if t})


class DashboardApp(ctk.CTk):
    """Desktop control panel wrapping configuration, credentials, scheduling, logs, and runs."""

    def __init__(
        self,
        *,
        config_path: Path | None = None,
        db: DatabaseManager | None = None,
        credential_manager: CredentialManager | None = None,
        scheduler: WindowsTaskScheduler | None = None,
    ) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title("RUET Meal Token Automation")
        self.geometry("1080x760")
        self.minsize(920, 640)

        self._config_path = config_path
        self.config_data: AppConfig = (
            load_config(config_path) if config_path else load_config()
        )
        self.db = db or DatabaseManager()
        self.creds = credential_manager or CredentialManager()
        self.scheduler = scheduler or WindowsTaskScheduler()
        self.notifier = DesktopNotifier(
            enabled=self.config_data.desktop_notifications,
            db=self.db,
        )

        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._history_view = "Purchases"
        self._log_view = "Errors & Warnings"

        self._build_layout()
        self._populate_settings_from_config()
        self._refresh_all()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ Layout
    def _build_layout(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        header = ctk.CTkFrame(self, corner_radius=0, height=74)
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=20, pady=12, sticky="w")
        ctk.CTkLabel(
            title_box,
            text="RUET Meal Token Automation",
            font=ctk.CTkFont(size=22, weight="bold"),
        ).pack(anchor="w")
        ctk.CTkLabel(
            title_box,
            text="Automated next-day dining token assistant  •  students.ruet.ac.bd",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        ).pack(anchor="w")

        controls = ctk.CTkFrame(header, fg_color="transparent")
        controls.grid(row=0, column=1, padx=20, pady=12, sticky="e")

        self.run_state_label = ctk.CTkLabel(
            controls,
            text="● Idle",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=("#1f6feb", "#58a6ff"),
        )
        self.run_state_label.pack(side="left", padx=(0, 14))

        self.start_btn = ctk.CTkButton(
            controls,
            text="Start Automation",
            width=140,
            command=lambda: self._start_run(mode_override=None),
        )
        self.start_btn.pack(side="left", padx=4)

        self.dry_run_btn = ctk.CTkButton(
            controls,
            text="Dry-Run",
            width=96,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=lambda: self._start_run(mode_override="dry_run"),
        )
        self.dry_run_btn.pack(side="left", padx=4)

        self.stop_btn = ctk.CTkButton(
            controls,
            text="Stop",
            width=74,
            fg_color="#c62828",
            hover_color="#a31f1f",
            state="disabled",
            command=self._stop_run,
        )
        self.stop_btn.pack(side="left", padx=(4, 0))

        # Main Tabview
        self.tabs = ctk.CTkTabview(self, anchor="nw")
        self.tabs.grid(row=1, column=0, padx=16, pady=(10, 14), sticky="nsew")

        self.tab_overview = self.tabs.add("Overview")
        self.tab_settings = self.tabs.add("Settings & Credentials")
        self.tab_history = self.tabs.add("Purchase History")
        self.tab_logs = self.tabs.add("Logs & Errors")

        self._build_overview_tab()
        self._build_settings_tab()
        self._build_history_tab()
        self._build_logs_tab()

    def _build_overview_tab(self) -> None:
        tab = self.tab_overview
        tab.grid_columnconfigure((0, 1), weight=1)
        tab.grid_rowconfigure(3, weight=1)

        # KPI Cards (2x2 clean grid)
        self.card_next_run = self._create_kpi_card(tab, 0, 0, "Next Scheduled Run", "Disabled")
        self.card_last_status = self._create_kpi_card(tab, 0, 1, "Last Execution Status", "No runs yet")
        self.card_active_cfg = self._create_kpi_card(tab, 1, 0, "Configured Meal & Mode", "Lunch • Semi-Auto")
        self.card_scheduler = self._create_kpi_card(tab, 1, 1, "Windows Task Scheduler", "Not Registered")

        # Quick Actions Row
        bar = ctk.CTkFrame(tab)
        bar.grid(row=2, column=0, columnspan=2, padx=8, pady=12, sticky="ew")

        self.toggle_sched_btn = ctk.CTkButton(
            bar,
            text="Enable Schedule",
            width=145,
            command=self._toggle_schedule_quick,
        )
        self.toggle_sched_btn.pack(side="left", padx=(12, 6), pady=10)

        self.cancel_upcoming_btn = ctk.CTkButton(
            bar,
            text="Cancel Upcoming",
            width=138,
            fg_color="#c62828",
            hover_color="#a31f1f",
            command=self._toggle_cancel_upcoming,
        )
        self.cancel_upcoming_btn.pack(side="left", padx=6, pady=10)

        ctk.CTkButton(
            bar,
            text="Refresh",
            width=95,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._refresh_all,
        ).pack(side="left", padx=6, pady=10)

        ctk.CTkButton(
            bar,
            text="Test Reminder",
            width=125,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._send_test_notification,
        ).pack(side="left", padx=6, pady=10)

        ctk.CTkButton(
            bar,
            text="Open Logs Folder",
            width=135,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=lambda: _open_folder(LOGS_DIR),
        ).pack(side="right", padx=12, pady=10)

        # Latest activity panel
        activity_frame = ctk.CTkFrame(tab)
        activity_frame.grid(row=3, column=0, columnspan=2, padx=8, pady=(0, 8), sticky="nsew")
        activity_frame.grid_columnconfigure(0, weight=1)
        activity_frame.grid_rowconfigure(1, weight=1)

        ctk.CTkLabel(
            activity_frame,
            text="Live Status & Recent Summary",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).grid(row=0, column=0, padx=14, pady=(12, 4), sticky="w")

        self.activity_box = ctk.CTkTextbox(
            activity_frame,
            font=ctk.CTkFont(family="Consolas", size=12),
            wrap="word",
            state="disabled",
        )
        self.activity_box.grid(row=1, column=0, padx=14, pady=(4, 14), sticky="nsew")

    def _create_kpi_card(
        self,
        parent: ctk.CTkFrame,
        row: int,
        col: int,
        heading: str,
        initial: str,
    ) -> tuple[ctk.CTkLabel, ctk.CTkLabel]:
        card = ctk.CTkFrame(parent)
        card.grid(row=row, column=col, padx=8, pady=8, sticky="nsew")
        ctk.CTkLabel(
            card,
            text=heading,
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color=("gray40", "gray70"),
        ).pack(anchor="w", padx=16, pady=(14, 2))
        value_lbl = ctk.CTkLabel(
            card,
            text=initial,
            font=ctk.CTkFont(size=18, weight="bold"),
            wraplength=430,
            justify="left",
        )
        value_lbl.pack(anchor="w", padx=16, pady=(0, 2))
        sub_lbl = ctk.CTkLabel(
            card,
            text="",
            font=ctk.CTkFont(size=12),
            text_color=("gray40", "gray70"),
            wraplength=430,
            justify="left",
        )
        sub_lbl.pack(anchor="w", padx=16, pady=(0, 14))
        return value_lbl, sub_lbl

    def _build_settings_tab(self) -> None:
        scroll = ctk.CTkScrollableFrame(self.tab_settings)
        scroll.pack(fill="both", expand=True, padx=4, pady=4)
        scroll.grid_columnconfigure((0, 1), weight=1)

        # --- Section 1: Portal & Browser ---
        sec_portal = ctk.CTkFrame(scroll)
        sec_portal.grid(row=0, column=0, padx=8, pady=8, sticky="nsew")
        sec_portal.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(sec_portal, text="Portal & Browser", font=ctk.CTkFont(size=15, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 8), sticky="w"
        )

        ctk.CTkLabel(sec_portal, text="Website URL:").grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self.url_entry = ctk.CTkEntry(sec_portal)
        self.url_entry.grid(row=1, column=1, padx=14, pady=6, sticky="ew")

        ctk.CTkLabel(sec_portal, text="Browser:").grid(row=2, column=0, padx=14, pady=6, sticky="w")
        self.browser_menu = ctk.CTkOptionMenu(sec_portal, values=list(VALID_BROWSER_CHANNELS))
        self.browser_menu.grid(row=2, column=1, padx=14, pady=6, sticky="w")

        self.show_browser_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            sec_portal,
            text="Show browser window during run (recommended)",
            variable=self.show_browser_var,
        ).grid(row=3, column=0, columnspan=2, padx=14, pady=6, sticky="w")

        self.notify_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            sec_portal,
            text="Enable Windows desktop notifications",
            variable=self.notify_var,
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=(6, 14), sticky="w")

        # --- Section 2: Secure Credentials ---
        sec_cred = ctk.CTkFrame(scroll)
        sec_cred.grid(row=0, column=1, padx=8, pady=8, sticky="nsew")
        sec_cred.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            sec_cred,
            text="Secure Login (Windows Credential Manager)",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 8), sticky="w")

        ctk.CTkLabel(sec_cred, text="Portal Email:").grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self.user_entry = ctk.CTkEntry(sec_cred, placeholder_text="you@example.com")
        self.user_entry.grid(row=1, column=1, padx=14, pady=6, sticky="ew")

        ctk.CTkLabel(sec_cred, text="Password:").grid(row=2, column=0, padx=14, pady=6, sticky="w")
        self.pass_entry = ctk.CTkEntry(
            sec_cred,
            placeholder_text="Stored only in Credential Manager",
            show="•",
        )
        self.pass_entry.grid(row=2, column=1, padx=14, pady=6, sticky="ew")

        self.cred_status_lbl = ctk.CTkLabel(
            sec_cred,
            text="Password status: Not configured",
            font=ctk.CTkFont(size=12),
            text_color=("gray35", "gray70"),
        )
        self.cred_status_lbl.grid(row=3, column=0, columnspan=2, padx=14, pady=4, sticky="w")

        cred_btns = ctk.CTkFrame(sec_cred, fg_color="transparent")
        cred_btns.grid(row=4, column=0, columnspan=2, padx=12, pady=(4, 6), sticky="w")
        ctk.CTkButton(cred_btns, text="Save Password", width=118, command=self._save_password).pack(side="left", padx=4)
        ctk.CTkButton(
            cred_btns,
            text="Remove Password",
            width=128,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._delete_password,
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            cred_btns,
            text="Clear Session",
            width=105,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._clear_session,
        ).pack(side="left", padx=4)

        self.manual_reauth_var = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            sec_cred,
            text="Require manual sign-in when session expires",
            variable=self.manual_reauth_var,
        ).grid(row=5, column=0, columnspan=2, padx=14, pady=(4, 14), sticky="w")

        # --- Section 3: Meal & Automation Mode ---
        sec_meal = ctk.CTkFrame(scroll)
        sec_meal.grid(row=1, column=0, padx=8, pady=8, sticky="nsew")
        sec_meal.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(sec_meal, text="Meal Selection & Mode", font=ctk.CTkFont(size=15, weight="bold")).grid(
            row=0, column=0, columnspan=2, padx=14, pady=(12, 8), sticky="w"
        )

        ctk.CTkLabel(sec_meal, text="Meal Type:").grid(row=1, column=0, padx=14, pady=6, sticky="w")
        self.meal_menu = ctk.CTkOptionMenu(sec_meal, values=list(MEAL_DISPLAY_TO_KEY.keys()))
        self.meal_menu.grid(row=1, column=1, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(sec_meal, text="Date Rule:").grid(row=2, column=0, padx=14, pady=6, sticky="w")
        ctk.CTkLabel(
            sec_meal,
            text="Next Day (server-locked by RUET portal)",
            text_color=("gray35", "gray70"),
        ).grid(row=2, column=1, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(sec_meal, text="Purchase Mode:").grid(row=3, column=0, padx=14, pady=6, sticky="w")
        self.mode_menu = ctk.CTkOptionMenu(sec_meal, values=list(MODE_DISPLAY_TO_KEY.keys()))
        self.mode_menu.grid(row=3, column=1, padx=14, pady=6, sticky="w")

        self.auto_confirm_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            sec_meal,
            text="I confirm automated prepaid Dining Wallet purchases are permitted\n"
                 "and explicitly authorize Fully Automatic submission.",
            variable=self.auto_confirm_var,
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=(8, 14), sticky="w")

        # --- Section 4: Schedule & Holidays ---
        sec_sched = ctk.CTkFrame(scroll)
        sec_sched.grid(row=1, column=1, padx=8, pady=8, sticky="nsew")
        sec_sched.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(
            sec_sched,
            text="Schedule, Holidays & Retries",
            font=ctk.CTkFont(size=15, weight="bold"),
        ).grid(row=0, column=0, columnspan=2, padx=14, pady=(12, 8), sticky="w")

        self.sched_enabled_var = tk.BooleanVar(value=False)
        ctk.CTkSwitch(
            sec_sched,
            text="Enable daily Windows Task Scheduler run",
            variable=self.sched_enabled_var,
        ).grid(row=1, column=0, columnspan=2, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(sec_sched, text="Time (HH:MM 24h):").grid(row=2, column=0, padx=14, pady=6, sticky="w")
        self.time_entry = ctk.CTkEntry(sec_sched, width=100, placeholder_text="20:00")
        self.time_entry.grid(row=2, column=1, padx=14, pady=6, sticky="w")

        ctk.CTkLabel(sec_sched, text="Days:").grid(row=3, column=0, padx=14, pady=6, sticky="nw")
        days_frame = ctk.CTkFrame(sec_sched, fg_color="transparent")
        days_frame.grid(row=3, column=1, padx=10, pady=4, sticky="w")
        self.day_vars: dict[str, tk.BooleanVar] = {}
        for idx, day_key in enumerate(VALID_WEEKDAYS):
            var = tk.BooleanVar(value=True)
            self.day_vars[day_key] = var
            ctk.CTkCheckBox(
                days_frame,
                text=WEEKDAY_LABELS[day_key],
                variable=var,
                width=58,
            ).grid(row=idx // 4, column=idx % 4, padx=3, pady=2, sticky="w")

        self.skip_holidays_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            sec_sched,
            text="Skip holidays (checks target meal date)",
            variable=self.skip_holidays_var,
        ).grid(row=4, column=0, columnspan=2, padx=14, pady=4, sticky="w")

        ctk.CTkLabel(sec_sched, text="Holiday Dates\n(YYYY-MM-DD):").grid(row=5, column=0, padx=14, pady=6, sticky="nw")
        self.holidays_box = ctk.CTkTextbox(sec_sched, height=62)
        self.holidays_box.grid(row=5, column=1, padx=14, pady=6, sticky="ew")

        retry_row = ctk.CTkFrame(sec_sched, fg_color="transparent")
        retry_row.grid(row=6, column=0, columnspan=2, padx=14, pady=(4, 6), sticky="w")
        self.retry_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(retry_row, text="Retry temporary failures:", variable=self.retry_var).pack(side="left")
        self.retries_entry = ctk.CTkEntry(retry_row, width=42)
        self.retries_entry.pack(side="left", padx=(8, 4))
        ctk.CTkLabel(retry_row, text="max, delay (s):").pack(side="left", padx=(4, 4))
        self.retry_delay_entry = ctk.CTkEntry(retry_row, width=52)
        self.retry_delay_entry.pack(side="left")

        self.adv_notify_var = tk.BooleanVar(value=True)
        ctk.CTkSwitch(
            sec_sched,
            text="Send advance purchase reminder before scheduled run",
            variable=self.adv_notify_var,
        ).grid(row=7, column=0, columnspan=2, padx=14, pady=(8, 4), sticky="w")

        rem_row = ctk.CTkFrame(sec_sched, fg_color="transparent")
        rem_row.grid(row=8, column=0, columnspan=2, padx=14, pady=(2, 4), sticky="w")
        ctk.CTkLabel(rem_row, text="Reminder interval (min):").pack(side="left", padx=(0, 8))
        self.reminder_menu = ctk.CTkComboBox(
            rem_row,
            values=[str(m) for m in VALID_REMINDER_INTERVALS],
            width=100,
        )
        self.reminder_menu.pack(side="left")

        self.second_rem_5_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            sec_sched,
            text="Also send a second reminder 5 minutes before purchase",
            variable=self.second_rem_5_var,
        ).grid(row=9, column=0, columnspan=2, padx=14, pady=(2, 12), sticky="w")

        # Save bar
        save_bar = ctk.CTkFrame(scroll, fg_color="transparent")
        save_bar.grid(row=2, column=0, columnspan=2, padx=8, pady=12, sticky="ew")
        ctk.CTkButton(
            save_bar,
            text="Save Configuration & Sync Schedule",
            width=260,
            height=38,
            command=self._save_settings,
        ).pack(side="right", padx=6)

        ctk.CTkButton(
            save_bar,
            text="Remove Scheduled Task",
            width=185,
            height=38,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=self._remove_task,
        ).pack(side="left", padx=6)

    def _build_history_tab(self) -> None:
        tab = self.tab_history
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, padx=8, pady=8, sticky="ew")

        self.history_seg = ctk.CTkSegmentedButton(
            top,
            values=["Purchases", "Executions", "Notifications", "Portal Cache"],
            command=self._on_history_view_change,
        )
        self.history_seg.set("Purchases")
        self.history_seg.pack(side="left")

        ctk.CTkButton(
            top,
            text="Refresh",
            width=95,
            command=self._refresh_history,
        ).pack(side="right")

        tree_container = ctk.CTkFrame(tab)
        tree_container.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")
        tree_container.grid_columnconfigure(0, weight=1)
        tree_container.grid_rowconfigure(0, weight=1)

        self.history_tree = ttk.Treeview(tree_container, show="headings")
        y_scroll = ttk.Scrollbar(tree_container, orient="vertical", command=self.history_tree.yview)
        self.history_tree.configure(yscrollcommand=y_scroll.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew", padx=(6, 0), pady=6)
        y_scroll.grid(row=0, column=1, sticky="ns", pady=6, padx=(0, 6))

    def _build_logs_tab(self) -> None:
        tab = self.tab_logs
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        top = ctk.CTkFrame(tab, fg_color="transparent")
        top.grid(row=0, column=0, padx=8, pady=8, sticky="ew")

        self.log_seg = ctk.CTkSegmentedButton(
            top,
            values=["Errors & Warnings", "All Events", "File Log Tail"],
            command=self._on_log_view_change,
        )
        self.log_seg.set("Errors & Warnings")
        self.log_seg.pack(side="left")

        ctk.CTkButton(
            top,
            text="Open Screenshots",
            width=135,
            fg_color=("gray75", "gray30"),
            hover_color=("gray65", "gray40"),
            text_color=("gray10", "gray95"),
            command=lambda: _open_folder(SCREENSHOTS_DIR),
        ).pack(side="right", padx=(6, 0))
        ctk.CTkButton(top, text="Refresh", width=90, command=self._refresh_logs).pack(side="right")

        self.logs_box = ctk.CTkTextbox(
            tab,
            font=ctk.CTkFont(family="Consolas", size=12),
            wrap="word",
            state="disabled",
        )
        self.logs_box.grid(row=1, column=0, padx=8, pady=(0, 8), sticky="nsew")

    # -------------------------------------------------------------- Config & Creds
    def _populate_settings_from_config(self) -> None:
        cfg = self.config_data
        self.url_entry.delete(0, "end")
        self.url_entry.insert(0, cfg.base_url)
        self.browser_menu.set(cfg.browser_channel)
        self.show_browser_var.set(not cfg.headless)
        self.notify_var.set(cfg.desktop_notifications)

        self.user_entry.delete(0, "end")
        self.user_entry.insert(0, cfg.username)
        self.manual_reauth_var.set(cfg.require_manual_login_on_expiry)
        self._update_cred_status_label()

        self.meal_menu.set(MEAL_KEY_TO_DISPLAY.get(cfg.meal_type, "Lunch"))
        self.mode_menu.set(MODE_KEY_TO_DISPLAY.get(cfg.purchase_mode, "Semi-Automatic (Default)"))
        self.auto_confirm_var.set(cfg.auto_mode_confirmed)

        self.sched_enabled_var.set(cfg.schedule_enabled)
        self.time_entry.delete(0, "end")
        self.time_entry.insert(0, cfg.schedule_time)
        for day_key, var in self.day_vars.items():
            var.set(day_key in cfg.schedule_days)
        self.skip_holidays_var.set(cfg.skip_holidays)
        self.holidays_box.delete("1.0", "end")
        self.holidays_box.insert("1.0", "\n".join(cfg.holidays))

        self.retry_var.set(cfg.retry_on_failure)
        self.retries_entry.delete(0, "end")
        self.retries_entry.insert(0, str(cfg.max_retries))
        self.retry_delay_entry.delete(0, "end")
        self.retry_delay_entry.insert(0, str(cfg.retry_delay_seconds))
        self.adv_notify_var.set(cfg.advance_notifications_enabled)
        self.reminder_menu.set(str(cfg.reminder_minutes_before))
        self.second_rem_5_var.set(cfg.second_reminder_5min)

    def _collect_config_from_ui(self) -> AppConfig:
        try:
            max_retries = int(self.retries_entry.get().strip() or "0")
            retry_delay = int(self.retry_delay_entry.get().strip() or "20")
        except ValueError as exc:
            raise ConfigValidationError("Max retries and retry delay must be whole numbers.") from exc

        selected_days = [d for d in VALID_WEEKDAYS if self.day_vars[d].get()]
        mode_key = MODE_DISPLAY_TO_KEY[self.mode_menu.get()]
        meal_key = MEAL_DISPLAY_TO_KEY[self.meal_menu.get()]

        try:
            reminder_minutes = int(self.reminder_menu.get().strip().split()[0])
        except (ValueError, IndexError) as exc:
            raise ConfigValidationError("Reminder interval must be a whole number of minutes (1-1440).") from exc

        cfg = AppConfig(
            base_url=self.url_entry.get().strip(),
            username=self.user_entry.get().strip(),
            browser_channel=self.browser_menu.get(),
            headless=not self.show_browser_var.get(),
            meal_type=meal_key,
            purchase_mode=mode_key,
            auto_mode_confirmed=bool(self.auto_confirm_var.get()),
            schedule_enabled=bool(self.sched_enabled_var.get()),
            schedule_time=self.time_entry.get().strip(),
            schedule_days=selected_days,
            purchase_date_rule="next_day",
            skip_holidays=bool(self.skip_holidays_var.get()),
            holiday_check_target="meal_date",
            holidays=_parse_holidays_text(self.holidays_box.get("1.0", "end")),
            retry_on_failure=bool(self.retry_var.get()),
            max_retries=max_retries,
            retry_delay_seconds=retry_delay,
            navigation_timeout_ms=self.config_data.navigation_timeout_ms,
            action_timeout_ms=self.config_data.action_timeout_ms,
            desktop_notifications=bool(self.notify_var.get()),
            advance_notifications_enabled=bool(self.adv_notify_var.get()),
            reminder_minutes_before=reminder_minutes,
            second_reminder_5min=bool(self.second_rem_5_var.get()),
            require_manual_login_on_expiry=bool(self.manual_reauth_var.get()),
        )
        cfg.validate()
        return cfg

    def _save_settings(self) -> None:
        try:
            cfg = self._collect_config_from_ui()
            if cfg.purchase_mode == "auto" and not cfg.auto_mode_confirmed:
                messagebox.showwarning(
                    "Confirmation Required",
                    "Fully Automatic mode requires checking the explicit authorization box before unattended purchases can run.",
                )
            if self._config_path:
                save_config(cfg, self._config_path)
            else:
                save_config(cfg)
            self.config_data = cfg
            self.notifier.enabled = cfg.desktop_notifications

            # Keep Windows Task Scheduler in sync cleanly.
            sched_msg = ""
            status = self.scheduler.get_status()
            if cfg.schedule_enabled:
                ok, msg = self.scheduler.register_task(cfg)
                sched_msg = f"\n\n{msg}" if ok else f"\n\nWarning: {msg}"
            elif status.exists:
                ok, msg = self.scheduler.register_task(cfg)
                sched_msg = f"\n\n{msg}" if ok else f"\n\nWarning: {msg}"

            self._update_cred_status_label()
            self._refresh_all()
            messagebox.showinfo("Settings Saved", f"Configuration saved successfully.{sched_msg}")
        except ConfigValidationError as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
        except Exception as exc:
            messagebox.showerror("Save Error", str(exc))

    def _update_cred_status_label(self) -> None:
        username = self.user_entry.get().strip() or self.config_data.username.strip()
        if not username:
            self.cred_status_lbl.configure(
                text="Password status: Enter portal email first",
                text_color=("gray35", "gray70"),
            )
            return
        try:
            has_pw = self.creds.has_password(username)
        except CredentialError as exc:
            self.cred_status_lbl.configure(
                text=f"Credential Manager error: {exc}",
                text_color="#d32f2f",
            )
            return
        if has_pw:
            self.cred_status_lbl.configure(
                text=f"Password status: Stored securely for {username}",
                text_color=("#1b7f37", "#3fb950"),
            )
        else:
            self.cred_status_lbl.configure(
                text=f"Password status: Not stored for {username}",
                text_color=("#b45309", "#f0b429"),
            )

    def _save_password(self) -> None:
        username = self.user_entry.get().strip()
        password = self.pass_entry.get()
        if not username or not password:
            messagebox.showwarning("Missing Fields", "Enter both portal email and password.")
            return
        try:
            self.creds.save_password(username, password)
            self.pass_entry.delete(0, "end")
            self.config_data.username = username
            if self._config_path:
                save_config(self.config_data, self._config_path)
            else:
                save_config(self.config_data)
            self._update_cred_status_label()
            messagebox.showinfo("Saved", "Password stored securely in Windows Credential Manager.")
        except Exception as exc:
            messagebox.showerror("Credential Error", str(exc))

    def _delete_password(self) -> None:
        username = self.user_entry.get().strip() or self.config_data.username.strip()
        if not username:
            return
        try:
            self.creds.delete_password(username)
            self._update_cred_status_label()
            messagebox.showinfo("Removed", "Saved password removed from Windows Credential Manager.")
        except Exception as exc:
            messagebox.showerror("Credential Error", str(exc))

    def _clear_session(self) -> None:
        clear_storage_state(DEFAULT_STORAGE_STATE_PATH)
        messagebox.showinfo(
            "Session Cleared",
            "Saved browser session cookies were removed. Next run will sign in fresh.",
        )

    def _toggle_schedule_quick(self) -> None:
        new_state = not self.config_data.schedule_enabled
        self.config_data.schedule_enabled = new_state
        self.sched_enabled_var.set(new_state)
        try:
            if self._config_path:
                save_config(self.config_data, self._config_path)
            else:
                save_config(self.config_data)
            ok, msg = self.scheduler.register_task(self.config_data)
            self._refresh_all()
            if ok:
                messagebox.showinfo("Schedule Updated", msg)
            else:
                messagebox.showwarning("Schedule Warning", msg)
        except Exception as exc:
            messagebox.showerror("Schedule Error", str(exc))

    def _remove_task(self) -> None:
        ok, msg = self.scheduler.delete_task()
        self.config_data.schedule_enabled = False
        self.sched_enabled_var.set(False)
        if self._config_path:
            save_config(self.config_data, self._config_path)
        else:
            save_config(self.config_data)
        self._refresh_all()
        if ok:
            messagebox.showinfo("Task Removed", msg)
        else:
            messagebox.showwarning("Task Scheduler", msg)

    def _toggle_cancel_upcoming(self) -> None:
        upcoming_date = compute_target_meal_date().isoformat()
        if self.db.is_purchase_cancelled(upcoming_date):
            self.db.clear_upcoming_cancellation(upcoming_date)
            self.db.log_event("INFO", "dashboard", "resumed", f"Cleared cancellation for {upcoming_date}.")
            self._append_activity(f"Upcoming purchase for {upcoming_date} is now ACTIVE again.")
        else:
            self.db.cancel_upcoming_purchase(
                upcoming_date,
                reason="Cancelled from desktop dashboard.",
            )
            self.db.log_event("INFO", "dashboard", "cancelled", f"Cancelled upcoming purchase for {upcoming_date}.")
            self._append_activity(f"Cancelled upcoming scheduled purchase for {upcoming_date}.")
            self.notifier.notify(
                "cancelled",
                message=f"Upcoming scheduled purchase for {upcoming_date} was cancelled.",
                meal_date=upcoming_date,
            )
        self._refresh_all()

    def _send_test_notification(self) -> None:
        from datetime import datetime, timedelta

        self.notifier.enabled = bool(self.notify_var.get())
        raw_lead = self.reminder_menu.get().strip().split()
        lead = int(raw_lead[0]) if raw_lead and raw_lead[0].isdigit() else self.config_data.reminder_minutes_before
        preview_dt = datetime.now() + timedelta(minutes=lead)
        meal_key = MEAL_DISPLAY_TO_KEY.get(self.meal_menu.get(), self.config_data.meal_type)
        meal_date = compute_target_meal_date(preview_dt.date()).isoformat()
        self.notifier.send_advance_reminder(
            scheduled_dt=preview_dt,
            meal_type=meal_key,
            meal_date=meal_date,
            lead_minutes=lead,
            remaining_minutes=lead,
        )
        self._refresh_history()

    # -------------------------------------------------------------- Automation Runs
    def _start_run(self, *, mode_override: str | None) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        try:
            cfg = self._collect_config_from_ui()
        except ConfigValidationError as exc:
            messagebox.showerror("Invalid Configuration", str(exc))
            return

        self.config_data = cfg
        self.notifier.enabled = cfg.desktop_notifications
        self._stop_event.clear()
        self._set_running_ui(True, mode_override or cfg.purchase_mode)
        self._append_activity(
            f"Starting {mode_override or cfg.purchase_mode} run for {MEAL_LABELS.get(cfg.meal_type, cfg.meal_type)}..."
        )

        trigger = "dry_run" if mode_override == "dry_run" else "manual"

        def worker() -> None:
            try:
                summary = run_automation(
                    cfg,
                    self.db,
                    self.creds,
                    notifier=self.notifier,
                    mode_override=mode_override,
                    trigger_source=trigger,
                    stop_event=self._stop_event,
                )
                self.after(0, lambda: self._on_run_finished(summary))
            except Exception as exc:
                self.after(0, lambda: self._on_run_crashed(str(exc)))

        self._worker = threading.Thread(target=worker, daemon=True)
        self._worker.start()

    def _stop_run(self) -> None:
        self._stop_event.set()
        self.run_state_label.configure(text="● Stopping...", text_color=("#b45309", "#f0b429"))
        self._append_activity("Stop requested — waiting for safe checkpoint...")

    def _set_running_ui(self, running: bool, label_mode: str = "") -> None:
        if running:
            self.start_btn.configure(state="disabled")
            self.dry_run_btn.configure(state="disabled")
            self.stop_btn.configure(state="normal")
            self.run_state_label.configure(
                text=f"● Running ({label_mode})",
                text_color=("#b45309", "#f0b429"),
            )
        else:
            self.start_btn.configure(state="normal")
            self.dry_run_btn.configure(state="normal")
            self.stop_btn.configure(state="disabled")
            self.run_state_label.configure(
                text="● Idle",
                text_color=("#1f6feb", "#58a6ff"),
            )

    def _on_run_finished(self, summary: ExecutionSummary) -> None:
        self._set_running_ui(False)
        self._append_activity(
            f"[{summary.status.upper()}] {summary.message} (attempts: {summary.attempts})"
        )
        self._refresh_all()

    def _on_run_crashed(self, error_text: str) -> None:
        self._set_running_ui(False)
        self._append_activity(f"[ERROR] {error_text}")
        self._refresh_all()

    def _append_activity(self, line: str) -> None:
        self.activity_box.configure(state="normal")
        self.activity_box.insert("end", line + "\n")
        self.activity_box.see("end")
        self.activity_box.configure(state="disabled")

    # -------------------------------------------------------------- Refresh Views
    def _refresh_all(self) -> None:
        cfg = self.config_data
        upcoming_date = compute_target_meal_date().isoformat()
        is_cancelled = self.db.is_purchase_cancelled(upcoming_date)
        if is_cancelled:
            self.cancel_upcoming_btn.configure(
                text=f"Undo Cancel ({upcoming_date[5:]})",
                fg_color="#1b7f37",
                hover_color="#166534",
            )
        else:
            self.cancel_upcoming_btn.configure(
                text=f"Cancel Upcoming ({upcoming_date[5:]})",
                fg_color="#c62828",
                hover_color="#a31f1f",
            )

        nxt = next_scheduled_datetime(cfg)
        if nxt:
            rems = next_reminder_datetimes(cfg)
            leads = compute_reminder_lead_minutes(cfg)
            rem_line = (
                f"Reminders: {' / '.join(f'{m}m' for m in leads)} before (next {rems[0].strftime('%H:%M')})"
                if rems
                else "Advance reminders: Off"
            )
            state_tag = "  [CANCELLED]" if is_cancelled else ""
            self.card_next_run[0].configure(text=nxt.strftime("%a %d %b %Y  %H:%M") + state_tag)
            self.card_next_run[1].configure(
                text=f"{rem_line}\nDays: {', '.join(d.upper() for d in cfg.schedule_days)}"
            )
            self.toggle_sched_btn.configure(text="Pause Schedule")
        else:
            self.card_next_run[0].configure(text="Paused / Disabled")
            self.card_next_run[1].configure(text="Enable in Settings or click button below")
            self.toggle_sched_btn.configure(text="Enable Schedule")

        last = self.db.get_last_execution()
        if last:
            status_txt = str(last["status"]).replace("_", " ").title()
            self.card_last_status[0].configure(text=status_txt)
            ts = str(last.get("finished_at") or last.get("started_at") or "")[:19].replace("T", " ")
            msg = str(last.get("message") or "")[:95]
            self.card_last_status[1].configure(text=f"{ts}\n{msg}")
        else:
            self.card_last_status[0].configure(text="No runs yet")
            self.card_last_status[1].configure(text="Try a safe Dry-Run first")

        mode_short = "Semi-Auto" if cfg.purchase_mode == "semi_auto" else (
            "Auto (Confirmed)" if cfg.auto_mode_confirmed else "Auto (Unconfirmed)"
        )
        self.card_active_cfg[0].configure(
            text=f"{MEAL_LABELS.get(cfg.meal_type, cfg.meal_type)}  •  {mode_short}"
        )
        self.card_active_cfg[1].configure(
            text=f"Browser: {cfg.browser_channel}  |  Holidays skipped: {'Yes' if cfg.skip_holidays else 'No'}"
        )

        task_status = self.scheduler.get_status()
        if task_status.exists:
            self.card_scheduler[0].configure(
                text=f"{task_status.state} ({'ON' if task_status.enabled else 'OFF'})"
            )
            self.card_scheduler[1].configure(
                text=f"Next OS Run: {task_status.next_run_time}\nLast Result: {task_status.last_result}"
            )
        else:
            self.card_scheduler[0].configure(text="Not Registered")
            self.card_scheduler[1].configure(text="Save/Enable Schedule to register task")

        self._refresh_history()
        self._refresh_logs()

    def _on_history_view_change(self, value: str) -> None:
        self._history_view = value
        self._refresh_history()

    def _refresh_history(self) -> None:
        tree = self.history_tree
        for item in tree.get_children():
            tree.delete(item)

        if self._history_view == "Purchases":
            cols = ("meal_date", "meal_type", "price", "status", "source", "balance", "note")
            headings = {
                "meal_date": ("Meal Date", 105),
                "meal_type": ("Meal", 90),
                "price": ("Price", 75),
                "status": ("Status", 145),
                "source": ("Source", 110),
                "balance": ("Balance After", 100),
                "note": ("Reference / Note", 320),
            }
            rows = [
                (
                    r["meal_date"],
                    r["meal_type"],
                    f"Tk {r['price']:.2f}" if r["price"] is not None else "-",
                    r["status"],
                    r["source"],
                    f"Tk {r['wallet_balance_after']:.2f}" if r["wallet_balance_after"] is not None else "-",
                    r["portal_reference"] or r["raw_note"] or "",
                )
                for r in self.db.get_purchase_history(limit=100)
            ]
        elif self._history_view == "Executions":
            cols = ("started_at", "trigger", "mode", "meal_date", "status", "attempts", "message")
            headings = {
                "started_at": ("Started", 145),
                "trigger": ("Trigger", 80),
                "mode": ("Mode", 85),
                "meal_date": ("Meal Date", 95),
                "status": ("Status", 135),
                "attempts": ("Tries", 50),
                "message": ("Message", 360),
            }
            rows = [
                (
                    str(r["started_at"])[:19].replace("T", " "),
                    r["trigger_source"],
                    r["mode"],
                    r["meal_date"] or "-",
                    r["status"],
                    r["attempt_count"],
                    r["message"] or "",
                )
                for r in self.db.get_recent_executions(limit=100)
            ]
        elif self._history_view == "Notifications":
            cols = ("created_at", "event_type", "meal_date", "scheduled_for", "delivered", "message")
            headings = {
                "created_at": ("Sent At", 145),
                "event_type": ("Event", 130),
                "meal_date": ("Meal Date", 95),
                "scheduled_for": ("Scheduled", 125),
                "delivered": ("Delivered", 75),
                "message": ("Message", 390),
            }
            rows = [
                (
                    str(r["created_at"])[:19].replace("T", " "),
                    r["event_type"],
                    r["meal_date"] or "-",
                    r["scheduled_for"] or "-",
                    "Yes" if r["delivered"] else "No",
                    r["message"] or "",
                )
                for r in self.db.get_notification_history(limit=150)
            ]
        else:
            cols = ("tx_date", "tx_type", "method", "amount", "status", "balance", "note")
            headings = {
                "tx_date": ("Date", 110),
                "tx_type": ("Type", 140),
                "method": ("Method", 85),
                "amount": ("Amount", 85),
                "status": ("Status", 95),
                "balance": ("Balance", 90),
                "note": ("Note", 320),
            }
            rows = [
                (
                    r["tx_date"] or "",
                    r["tx_type"] or "",
                    r["method"] or "",
                    f"Tk {r['amount']:.2f}" if r["amount"] is not None else "-",
                    r["status"] or "",
                    f"Tk {r['balance_after']:.2f}" if r["balance_after"] is not None else "-",
                    r["note"] or "",
                )
                for r in self.db.get_portal_transactions(limit=100)
            ]

        tree["columns"] = cols
        for col in cols:
            title, width = headings[col]
            tree.heading(col, text=title)
            tree.column(col, width=width, anchor="w")
        for row in rows:
            tree.insert("", "end", values=row)

    def _on_log_view_change(self, value: str) -> None:
        self._log_view = value
        self._refresh_logs()

    def _refresh_logs(self) -> None:
        lines: list[str] = []
        if self._log_view == "Errors & Warnings":
            for ev in self.db.get_error_logs(limit=150):
                ts = str(ev["created_at"])[:19].replace("T", " ")
                lines.append(f"{ts} | {ev['level']:<8} | {ev['event_type']} | {ev['message']}")
        elif self._log_view == "All Events":
            for ev in self.db.get_events(limit=150):
                ts = str(ev["created_at"])[:19].replace("T", " ")
                lines.append(f"{ts} | {ev['level']:<8} | {ev['event_type']} | {ev['message']}")
        else:
            if DEFAULT_LOG_PATH.exists():
                content = DEFAULT_LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
                lines = content[-180:]
            else:
                lines = ["No log file written yet."]

        if not lines:
            lines = ["No matching log entries."]

        self.logs_box.configure(state="normal")
        self.logs_box.delete("1.0", "end")
        self.logs_box.insert("1.0", "\n".join(lines))
        self.logs_box.configure(state="disabled")

    def _on_close(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            if not messagebox.askyesno(
                "Automation Running",
                "An automation run is still active. Stop it and close the dashboard?",
            ):
                return
            self._stop_event.set()
        self.destroy()


def launch_dashboard() -> None:
    """Create and run the desktop dashboard event loop."""
    app = DashboardApp()
    app.mainloop()
