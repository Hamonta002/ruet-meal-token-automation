"""Application configuration, verified RUET portal selectors, logging, and secure credentials."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
SCREENSHOTS_DIR = LOGS_DIR / "screenshots"
DEFAULT_CONFIG_PATH = CONFIG_DIR / "local_settings.json"
DEFAULT_DB_PATH = DATA_DIR / "meal_tokens.db"
DEFAULT_LOG_PATH = LOGS_DIR / "meal_token_automation.log"
DEFAULT_STORAGE_STATE_PATH = DATA_DIR / "browser_state.json"

DEFAULT_BASE_URL = "https://students.ruet.ac.bd"
KEYRING_SERVICE_NAME = "RUETMealTokenAutomation"

VALID_MEAL_TYPES: tuple[str, ...] = ("lunch", "dinner", "both")
VALID_PURCHASE_MODES: tuple[str, ...] = ("semi_auto", "auto")
VALID_BROWSER_CHANNELS: tuple[str, ...] = ("chrome", "msedge", "chromium")
VALID_REMINDER_INTERVALS: tuple[int, ...] = (5, 10, 15, 30)
MIN_REMINDER_MINUTES = 1
MAX_REMINDER_MINUTES = 1440
VALID_WEEKDAYS: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAY_INDEX_TO_KEY: dict[int, str] = {
    0: "mon",
    1: "tue",
    2: "wed",
    3: "thu",
    4: "fri",
    5: "sat",
    6: "sun",
}
MEAL_LABELS: dict[str, str] = {
    "lunch": "Lunch",
    "dinner": "Dinner",
    "both": "Lunch & Dinner",
}

# Portal endpoints verified via read-only inspection of https://students.ruet.ac.bd
PORTAL_PATHS: dict[str, str] = {
    "login": "/login",
    "dashboard": "/dashboard",
    "dining": "/student/dining",
    "dining_token_submit": "/student/dining/token",
    "dining_transactions": "/student/dining/transactions",
    "instructions": "/student/instructions",
    "logout": "/logout",
}

# Selectors verified from the live authenticated RUET Student Portal DOM.
# Regular token selectors are strictly scoped to the regular token form action
# because the Guest Coupon form also uses name="meal_type" and has a misconfigured
# <label for="meal_type"> pointing to the regular meal select.
PORTAL_SELECTORS: dict[str, str] = {
    "login_form": 'form[method="POST"][action$="/login"]',
    "login_email": 'form[method="POST"][action$="/login"] input#email[name="email"]',
    "login_password": 'form[method="POST"][action$="/login"] input#password[name="password"]',
    "login_remember": 'form[method="POST"][action$="/login"] input#remember_me[name="remember"]',
    "login_submit": 'form[method="POST"][action$="/login"] button[type="submit"]',
    "login_error_alerts": '.alert, .invalid-feedback, [role="alert"]',
    "sidebar_menu": "#layout-menu",
    "logout_form": 'form[action$="/logout"]',
    "dashboard_summary_cards": ".card .card-body .row.text-center .col-md-4",
    "dining_wallet_balance": ".card h2.mb-2",
    "dining_meal_rate_text": ".card p.text-muted.mb-3",
    "regular_token_form": 'form[method="POST"][action$="/student/dining/token"]',
    "regular_token_date_input": 'form[method="POST"][action$="/student/dining/token"] input[type="text"][disabled]',
    "regular_token_meal_select": 'form[method="POST"][action$="/student/dining/token"] select#meal_type[name="meal_type"]',
    "regular_token_submit_btn": 'form[method="POST"][action$="/student/dining/token"] button[type="submit"]',
    "regular_token_csrf_input": 'form[method="POST"][action$="/student/dining/token"] input[name="_token"]',
    "token_barcode_img": "img.meal-token-barcode",
    "barcode_modal": "#barcode-modal",
    "barcode_modal_token": "#barcode-modal-token",
    "tx_filter_form": 'form[method="POST"][action$="/student/dining/transactions"]',
    "tx_filter_type": "#filter_type",
    "tx_filter_status": "#filter_status",
    "tx_filter_date_from": "#filter_date_from",
    "tx_filter_date_to": "#filter_date_to",
    "tx_filter_submit": 'form[method="POST"][action$="/student/dining/transactions"] button[type="submit"]',
    "tx_table": "table.table",
    "tx_table_rows": "table.table tbody tr",
}

MealType = Literal["lunch", "dinner", "both"]
PurchaseMode = Literal["semi_auto", "auto"]
BrowserChannel = Literal["chrome", "msedge", "chromium"]

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SENSITIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'("password"\s*:\s*")[^"]*(")', re.IGNORECASE),
    re.compile(r'(password\s*[=:]\s*)\S+', re.IGNORECASE),
    re.compile(r'(_token\s*[=:]\s*)\S+', re.IGNORECASE),
    re.compile(r'(csrf[-_]?token\s*[=:]\s*)\S+', re.IGNORECASE),
    re.compile(r'(telegram_bot_token\s*[=:]\s*)\S+', re.IGNORECASE),
    re.compile(r'(bot)\d+:[A-Za-z0-9_-]{20,}', re.IGNORECASE),
    re.compile(r'(set-cookie\s*:\s*)\S+', re.IGNORECASE),
)


class ConfigValidationError(ValueError):
    """Raised when configuration values fail safety or format validation."""


@dataclass
class AppConfig:
    """Non-sensitive application configuration persisted to local_settings.json."""

    base_url: str = DEFAULT_BASE_URL
    username: str = ""
    browser_channel: str = "chrome"
    headless: bool = False
    meal_type: str = "lunch"
    purchase_mode: str = "semi_auto"
    auto_mode_confirmed: bool = False
    schedule_enabled: bool = False
    schedule_time: str = "20:00"
    schedule_days: list[str] = field(default_factory=lambda: list(VALID_WEEKDAYS))
    purchase_date_rule: str = "next_day"
    skip_holidays: bool = True
    holiday_check_target: str = "meal_date"
    holidays: list[str] = field(default_factory=list)
    retry_on_failure: bool = True
    max_retries: int = 3
    retry_delay_seconds: int = 20
    navigation_timeout_ms: int = 30000
    action_timeout_ms: int = 15000
    desktop_notifications: bool = True
    advance_notifications_enabled: bool = True
    reminder_minutes_before: int = 10
    second_reminder_5min: bool = False
    require_manual_login_on_expiry: bool = False

    def normalized_base_url(self) -> str:
        """Return base URL without trailing slash."""
        return self.base_url.strip().rstrip("/")

    def portal_url(self, key: str) -> str:
        """Build full URL for a known portal path key."""
        if key not in PORTAL_PATHS:
            raise KeyError(f"Unknown portal path key: {key}")
        return f"{self.normalized_base_url()}{PORTAL_PATHS[key]}"

    def validate(self) -> None:
        """Validate all config fields and raise ConfigValidationError if invalid."""
        parsed = urlparse(self.normalized_base_url())
        if parsed.scheme != "https" or not parsed.netloc:
            raise ConfigValidationError(
                "Website URL must be a valid HTTPS URL (e.g. https://students.ruet.ac.bd)."
            )
        if self.browser_channel not in VALID_BROWSER_CHANNELS:
            raise ConfigValidationError(
                f"Invalid browser_channel '{self.browser_channel}'. "
                f"Expected one of: {', '.join(VALID_BROWSER_CHANNELS)}."
            )
        if self.meal_type not in VALID_MEAL_TYPES:
            raise ConfigValidationError(
                f"Invalid meal_type '{self.meal_type}'. "
                f"Expected one of: {', '.join(VALID_MEAL_TYPES)}."
            )
        if self.purchase_mode not in VALID_PURCHASE_MODES:
            raise ConfigValidationError(
                f"Invalid purchase_mode '{self.purchase_mode}'. "
                f"Expected one of: {', '.join(VALID_PURCHASE_MODES)}."
            )
        if not _TIME_RE.match(self.schedule_time):
            raise ConfigValidationError(
                f"Invalid schedule_time '{self.schedule_time}'. Use 24-hour HH:MM format."
            )
        if not self.schedule_days:
            raise ConfigValidationError("At least one scheduled weekday must be selected.")
        invalid_days = [d for d in self.schedule_days if d not in VALID_WEEKDAYS]
        if invalid_days:
            raise ConfigValidationError(
                f"Invalid weekday entries: {', '.join(invalid_days)}. "
                f"Expected values from: {', '.join(VALID_WEEKDAYS)}."
            )
        if self.purchase_date_rule != "next_day":
            raise ConfigValidationError(
                "RUET Student Portal only supports next-day meal token purchases ('next_day')."
            )
        if self.holiday_check_target not in ("meal_date", "run_date"):
            raise ConfigValidationError(
                "holiday_check_target must be 'meal_date' or 'run_date'."
            )
        for day_str in self.holidays:
            if not _DATE_RE.match(day_str):
                raise ConfigValidationError(
                    f"Invalid holiday date '{day_str}'. Expected YYYY-MM-DD."
                )
            try:
                date.fromisoformat(day_str)
            except ValueError as exc:
                raise ConfigValidationError(f"Invalid holiday calendar date '{day_str}'.") from exc
        if not (0 <= self.max_retries <= 5):
            raise ConfigValidationError("max_retries must be between 0 and 5.")
        if not (1 <= self.retry_delay_seconds <= 300):
            raise ConfigValidationError("retry_delay_seconds must be between 1 and 300.")
        if not (5000 <= self.navigation_timeout_ms <= 120000):
            raise ConfigValidationError("navigation_timeout_ms must be between 5000 and 120000.")
        if not (3000 <= self.action_timeout_ms <= 60000):
            raise ConfigValidationError("action_timeout_ms must be between 3000 and 60000.")
        if (
            isinstance(self.reminder_minutes_before, bool)
            or not isinstance(self.reminder_minutes_before, int)
            or not (MIN_REMINDER_MINUTES <= self.reminder_minutes_before <= MAX_REMINDER_MINUTES)
        ):
            raise ConfigValidationError(
                f"Invalid reminder_minutes_before '{self.reminder_minutes_before}'. "
                f"Enter a whole number between {MIN_REMINDER_MINUTES} and {MAX_REMINDER_MINUTES} minutes."
            )

    def to_dict(self) -> dict[str, Any]:
        """Serialize non-sensitive configuration values."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        """Create AppConfig from a dictionary, ignoring unknown keys safely."""
        known_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in known_fields}
        # Never allow secrets to linger if someone manually edits the JSON file.
        if "password" in data:
            raise ConfigValidationError(
                "Passwords must NOT be placed in local_settings.json. "
                "Use Windows Credential Manager via save_password()."
            )
        cfg = cls(**filtered)
        cfg.schedule_days = [d.lower() for d in cfg.schedule_days]
        cfg.holidays = sorted(set(cfg.holidays))
        cfg.validate()
        return cfg


def ensure_directories() -> None:
    """Create required runtime directories if they do not exist."""
    for directory in (CONFIG_DIR, DATA_DIR, LOGS_DIR, SCREENSHOTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Load and validate configuration from JSON, returning defaults if missing."""
    if not config_path.exists():
        cfg = AppConfig()
        cfg.validate()
        return cfg
    raw_text = config_path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ConfigValidationError(f"Configuration file {config_path} must contain a JSON object.")
    return AppConfig.from_dict(data)


def save_config(config: AppConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Validate and atomically write non-sensitive configuration to JSON."""
    config.validate()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = config_path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(config.to_dict(), indent=2), encoding="utf-8")
    os.replace(tmp_path, config_path)


def compute_target_meal_date(run_date: date | None = None) -> date:
    """Return the meal date that RUET's next-day purchase form targets."""
    base = run_date if run_date is not None else datetime.now().date()
    return base + timedelta(days=1)


def should_run_on_date(config: AppConfig, run_date: date | None = None) -> tuple[bool, str]:
    """Check whether automation is eligible to run on `run_date` based on weekday/holidays."""
    today = run_date if run_date is not None else datetime.now().date()
    weekday_key = WEEKDAY_INDEX_TO_KEY[today.weekday()]
    if weekday_key not in config.schedule_days:
        return False, f"Skipped: {weekday_key.upper()} is not in configured schedule days."
    if config.skip_holidays and config.holidays:
        check_date = (
            compute_target_meal_date(today)
            if config.holiday_check_target == "meal_date"
            else today
        )
        check_iso = check_date.isoformat()
        if check_iso in config.holidays:
            return (
                False,
                f"Skipped: {check_iso} ({config.holiday_check_target}) is marked as a holiday.",
            )
    return True, "Eligible to run."


def compute_reminder_lead_minutes(config: AppConfig) -> list[int]:
    """Return sorted descending reminder offsets in minutes (deduped)."""
    if not (config.desktop_notifications and config.advance_notifications_enabled):
        return []
    leads = {config.reminder_minutes_before}
    if config.second_reminder_5min:
        leads.add(5)
    return sorted(leads, reverse=True)


def compute_trigger_time_and_days(config: AppConfig) -> tuple[str, list[str]]:
    """Return the Task Scheduler start HH:MM and weekdays adjusted for advance reminders.

    Handles midnight wrap-around cleanly (e.g. 00:05 MON minus 15m -> 23:50 SUN).
    """
    leads = compute_reminder_lead_minutes(config)
    max_lead = max(leads) if leads else 0
    if max_lead == 0:
        return config.schedule_time, list(config.schedule_days)

    hour_str, minute_str = config.schedule_time.split(":")
    total_minutes = int(hour_str) * 60 + int(minute_str) - max_lead
    day_shift = 0
    while total_minutes < 0:
        total_minutes += 24 * 60
        day_shift -= 1

    trig_hour, trig_min = divmod(total_minutes, 60)
    trig_time = f"{trig_hour:02d}:{trig_min:02d}"

    shifted_days: list[str] = []
    for day_key in config.schedule_days:
        idx = VALID_WEEKDAYS.index(day_key)
        shifted_key = VALID_WEEKDAYS[(idx + day_shift) % 7]
        if shifted_key not in shifted_days:
            shifted_days.append(shifted_key)
    return trig_time, shifted_days


def next_scheduled_datetime(config: AppConfig, now: datetime | None = None) -> datetime | None:
    """Calculate the next eligible scheduled run timestamp, or None if disabled."""
    if not config.schedule_enabled:
        return None
    current = now if now is not None else datetime.now()
    hour_str, minute_str = config.schedule_time.split(":")
    target_time = time(hour=int(hour_str), minute=int(minute_str))
    for offset in range(0, 366):
        candidate_date = current.date() + timedelta(days=offset)
        candidate_dt = datetime.combine(candidate_date, target_time)
        if candidate_dt <= current:
            continue
        eligible, _ = should_run_on_date(config, candidate_date)
        if eligible:
            return candidate_dt
    return None


def next_reminder_datetimes(
    config: AppConfig,
    now: datetime | None = None,
) -> list[datetime]:
    """Return upcoming advance reminder timestamps for the next eligible scheduled run."""
    run_dt = next_scheduled_datetime(config, now=now)
    if run_dt is None:
        return []
    return [run_dt - timedelta(minutes=lead) for lead in compute_reminder_lead_minutes(config)]


class KeyringBackend(Protocol):
    """Protocol matching the subset of keyring functions used by CredentialManager."""

    def get_password(self, service_name: str, username: str) -> str | None: ...
    def set_password(self, service_name: str, username: str, password: str) -> None: ...
    def delete_password(self, service_name: str, username: str) -> None: ...


class CredentialError(RuntimeError):
    """Raised when secure credential retrieval or storage fails."""


class CredentialManager:
    """Stores portal passwords exclusively in Windows Credential Manager via keyring."""

    def __init__(
        self,
        service_name: str = KEYRING_SERVICE_NAME,
        backend: KeyringBackend | None = None,
    ) -> None:
        self.service_name = service_name
        self._backend = backend

    def _get_backend(self) -> KeyringBackend:
        if self._backend is not None:
            return self._backend
        import keyring

        return keyring

    def save_password(self, username: str, password: str) -> None:
        """Persist password securely for the given portal username."""
        clean_user = username.strip()
        if not clean_user:
            raise CredentialError("Username cannot be empty when saving credentials.")
        if not password:
            raise CredentialError("Password cannot be empty when saving credentials.")
        try:
            self._get_backend().set_password(self.service_name, clean_user, password)
        except Exception as exc:
            raise CredentialError(f"Failed to store password in Credential Manager: {exc}") from exc

    def get_password(self, username: str) -> str | None:
        """Retrieve password for the given username without logging or caching plaintext."""
        clean_user = username.strip()
        if not clean_user:
            return None
        try:
            return self._get_backend().get_password(self.service_name, clean_user)
        except Exception as exc:
            raise CredentialError(f"Failed to read password from Credential Manager: {exc}") from exc

    def has_password(self, username: str) -> bool:
        """Return True if a non-empty password exists for `username`."""
        return bool(self.get_password(username))

    def delete_password(self, username: str) -> None:
        """Delete stored password for the given username if present."""
        clean_user = username.strip()
        if not clean_user:
            return
        backend = self._get_backend()
        try:
            backend.delete_password(self.service_name, clean_user)
        except Exception as exc:
            # Ignore missing entry errors cleanly across keyring backends.
            if "not found" in str(exc).lower() or exc.__class__.__name__ == "PasswordDeleteError":
                return
            raise CredentialError(
                f"Failed to delete password from Credential Manager: {exc}"
            ) from exc


class SensitiveDataFilter(logging.Filter):
    """Best-effort redaction filter preventing passwords/tokens from entering logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            return True
        redacted = rendered
        for pattern in _SENSITIVE_PATTERNS:
            if pattern.groups == 2:
                redacted = pattern.sub(r"\1[REDACTED]\2", redacted)
            else:
                redacted = pattern.sub(r"\1[REDACTED]", redacted)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


def configure_logging(
    log_path: Path = DEFAULT_LOG_PATH,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure rotating file + console logging for the application."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("meal_token_automation")
    logger.setLevel(level)
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SensitiveDataFilter()

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redactor)

    logger.addHandler(file_handler)
    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(formatter)
        console_handler.addFilter(redactor)
        logger.addHandler(console_handler)
    return logger
