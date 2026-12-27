"""Unit tests for configuration, secure credentials, logging redaction, and SQLite database."""

from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path

import pytest

from config.settings import (
    AppConfig,
    ConfigValidationError,
    CredentialError,
    CredentialManager,
    PORTAL_SELECTORS,
    SensitiveDataFilter,
    compute_target_meal_date,
    load_config,
    next_scheduled_datetime,
    save_config,
    should_run_on_date,
)
from database.db_manager import DatabaseManager, DuplicatePurchaseError


class InMemoryKeyring:
    """Simple test double matching keyring's interface."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service_name: str, username: str) -> str | None:
        return self._store.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        self._store[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        key = (service_name, username)
        if key not in self._store:
            raise KeyError("Password not found")
        del self._store[key]


def test_default_config_is_safe_and_valid() -> None:
    cfg = AppConfig()
    cfg.validate()
    assert cfg.purchase_mode == "semi_auto"
    assert cfg.auto_mode_confirmed is False
    assert cfg.schedule_enabled is False
    assert cfg.browser_channel == "chrome"
    assert cfg.desktop_notifications is True
    assert cfg.portal_url("dining") == "https://students.ruet.ac.bd/student/dining"


def test_regular_selectors_are_strictly_scoped() -> None:
    for key in (
        "regular_token_meal_select",
        "regular_token_submit_btn",
        "regular_token_date_input",
        "regular_token_csrf_input",
    ):
        assert "/student/dining/token" in PORTAL_SELECTORS[key]
        assert "guest-coupon" not in PORTAL_SELECTORS[key]


def test_save_and_load_config_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local_settings.json"
    cfg = AppConfig(
        username="student@example.edu",
        meal_type="both",
        schedule_enabled=True,
        schedule_time="19:30",
        schedule_days=["sun", "mon", "tue"],
        holidays=["2026-12-28"],
    )
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)
    assert loaded == cfg


def test_config_rejects_plaintext_password(tmp_path: Path) -> None:
    cfg_path = tmp_path / "local_settings.json"
    cfg_path.write_text('{"password": "secret"}', encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="Windows Credential Manager"):
        load_config(cfg_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "http://students.ruet.ac.bd"},
        {"meal_type": "breakfast"},
        {"purchase_mode": "yolo"},
        {"browser_channel": "safari"},
        {"schedule_time": "25:00"},
        {"schedule_days": []},
        {"holidays": ["28-12-2026"]},
        {"max_retries": 99},
    ],
)
def test_config_validation_rejects_bad_values(kwargs: dict) -> None:
    cfg = AppConfig(**kwargs)
    with pytest.raises(ConfigValidationError):
        cfg.validate()


def test_schedule_eligibility_and_next_run() -> None:
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="20:00",
        schedule_days=["sun", "mon", "tue", "wed", "thu"],
        skip_holidays=True,
        holiday_check_target="meal_date",
        holidays=["2026-12-28"],  # Monday -> skips Sunday 2026-12-27 run
    )
    sunday = date(2026, 12, 27)
    assert compute_target_meal_date(sunday) == date(2026, 12, 28)

    ok, reason = should_run_on_date(cfg, sunday)
    assert not ok
    assert "holiday" in reason.lower()

    friday = date(2027, 1, 1)
    ok_fri, reason_fri = should_run_on_date(cfg, friday)
    assert not ok_fri
    assert "FRI" in reason_fri

    nxt = next_scheduled_datetime(cfg, datetime(2026, 12, 27, 15, 0))
    assert nxt == datetime(2026, 12, 28, 20, 0)

    cfg.schedule_enabled = False
    assert next_scheduled_datetime(cfg, datetime(2026, 12, 27, 15, 0)) is None


def test_credential_manager_uses_backend_without_leaking() -> None:
    backend = InMemoryKeyring()
    creds = CredentialManager(backend=backend)
    assert creds.has_password("student1") is False

    creds.save_password("student1", "s3cr3t!")
    assert creds.has_password("student1") is True
    assert creds.get_password("student1") == "s3cr3t!"

    creds.delete_password("student1")
    assert creds.get_password("student1") is None
    creds.delete_password("student1")  # idempotent

    with pytest.raises(CredentialError):
        creds.save_password("", "x")
    with pytest.raises(CredentialError):
        creds.save_password("student1", "")


def test_log_redaction_filter() -> None:
    flt = SensitiveDataFilter()
    rec = logging.LogRecord(
        "meal_token_automation",
        logging.INFO,
        __file__,
        1,
        'Submitting password=mysecret _token=abcd1234',
        (),
        None,
    )
    assert flt.filter(rec) is True
    msg = rec.getMessage()
    assert "mysecret" not in msg
    assert "abcd1234" not in msg
    assert "[REDACTED]" in msg


def test_db_prevents_duplicate_active_purchases(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "test.db")
    exec1 = db.start_execution(
        trigger_source="manual", mode="auto", meal_date="2026-12-28", meal_type="lunch"
    )
    p1 = db.reserve_purchase(
        meal_date="2026-12-28",
        meal_type="lunch",
        price=40.0,
        source="local_auto",
        execution_id=exec1,
    )
    assert db.has_active_purchase("2026-12-28") is True

    with pytest.raises(DuplicatePurchaseError):
        db.reserve_purchase(
            meal_date="2026-12-28",
            meal_type="dinner",
            price=40.0,
            source="local_auto",
            execution_id=exec1,
        )

    db.mark_purchase_completed(
        p1,
        portal_reference="Meal token purchase for 2026-12-28",
        wallet_balance_after=160.0,
    )
    db.finish_execution(
        exec1,
        status="success",
        message="Purchased Lunch.",
        price=40.0,
        wallet_balance_before=200.0,
        wallet_balance_after=160.0,
    )
    assert db.get_last_execution()["status"] == "success"

    # A failed reservation releases the lock for retry.
    p2 = db.reserve_purchase(
        meal_date="2026-12-29",
        meal_type="lunch",
        price=40.0,
        source="local_auto",
    )
    db.mark_purchase_failed(p2, status="failed", raw_note="Network timeout before submit")
    assert db.has_active_purchase("2026-12-29") is False
    p3 = db.reserve_purchase(
        meal_date="2026-12-29",
        meal_type="lunch",
        price=40.0,
        source="local_auto",
    )
    assert p3 != p2


def test_db_portal_transactions_dedup_and_error_logs() -> None:
    db = DatabaseManager(":memory:")
    tx = {
        "tx_date": "26 Dec 2026",
        "tx_type": "Deduction",
        "method": "Wallet",
        "amount": 80.0,
        "status": "Completed",
        "balance_after": 120.0,
        "note": "Meal token purchase for 2026-12-27",
        "extracted_meal_date": "2026-12-27",
    }
    assert db.upsert_portal_transactions([tx, tx]) == 1
    assert db.upsert_portal_transactions([tx]) == 0
    assert db.has_portal_meal_deduction("2026-12-27") is True
    assert db.has_portal_meal_deduction("2026-12-30") is False

    db.log_event("INFO", "test", "startup", "Started")
    db.log_event("ERROR", "login", "login_failed", "Invalid credentials")
    assert len(db.get_error_logs()) == 1
    assert db.get_error_logs()[0]["event_type"] == "login_failed"
    db.close()
