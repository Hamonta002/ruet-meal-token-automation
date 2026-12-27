"""Unit tests for the headless Android/iOS Telegram Bot & always-on server entrypoint."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

import server_main
from config.settings import AppConfig, SensitiveDataFilter
from database.db_manager import DatabaseManager
from notifications.telegram_bot import (
    TelegramBotService,
    TelegramClient,
    TelegramNotifier,
)


class FakeTelegramHTTP:
    """In-memory Telegram Bot API mock."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, payload))
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": len(self.calls)}}
        return {"ok": True, "result": True}

    def sent_messages(self) -> list[dict[str, Any]]:
        return [p for m, p in self.calls if m == "sendMessage"]


def test_log_redacts_telegram_bot_token() -> None:
    flt = SensitiveDataFilter()
    rec = logging.LogRecord(
        "meal_token_automation",
        logging.INFO,
        __file__,
        1,
        "Calling https://api.telegram.org/bot123456789:ABCDEFghijklmnopQRSTuvwx_12345/sendMessage",
        (),
        None,
    )
    assert flt.filter(rec) is True
    msg = rec.getMessage()
    assert "ABCDEFghijklmnopQRSTuvwx_12345" not in msg
    assert "[REDACTED]" in msg


def test_telegram_notifier_buttons_and_dedupe() -> None:
    http = FakeTelegramHTTP()
    client = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY", http_fn=http)
    db = DatabaseManager(":memory:")
    notifier = TelegramNotifier(client, chat_id=999, enabled=True, db=db)

    sched = datetime(2026, 12, 28, 18, 30)
    assert notifier.send_advance_reminder(
        scheduled_dt=sched,
        meal_type="both",
        meal_date="2026-12-29",
        lead_minutes=10,
        remaining_minutes=10,
    ) is True
    # Duplicate must be suppressed by SQLite dedupe_key.
    assert notifier.send_advance_reminder(
        scheduled_dt=sched,
        meal_type="both",
        meal_date="2026-12-29",
        lead_minutes=10,
        remaining_minutes=9.9,
    ) is False

    msgs = http.sent_messages()
    assert len(msgs) == 1
    assert "18:30" in msgs[0]["text"]
    assert "Lunch & Dinner" in msgs[0]["text"]
    assert "2026-12-29" in msgs[0]["text"]
    assert "10 minutes" in msgs[0]["text"]
    rows = msgs[0]["reply_markup"]["inline_keyboard"]
    assert rows[0][0]["callback_data"] == "buy_now:2026-12-29"
    assert "Buy Now" in rows[0][0]["text"]
    assert rows[1][0]["callback_data"] == "cancel:2026-12-29"
    assert rows[1][1]["callback_data"] == "pause"
    db.close()


def test_unauthorized_users_are_silently_rejected(tmp_path: Path) -> None:
    http = FakeTelegramHTTP()
    client = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY", http_fn=http)
    db = DatabaseManager(tmp_path / "bot.db")
    cfg = AppConfig(schedule_enabled=True, schedule_time="18:30")
    svc = TelegramBotService(
        client=client,
        allowed_user_id=777001,
        config=cfg,
        db=db,
        run_purchase_fn=lambda *_a: (_ for _ in ()).throw(AssertionError("Must not run")),
        config_path=tmp_path / "cfg.json",
        now_fn=lambda: datetime(2026, 12, 28, 18, 0),
    )

    svc.handle_update({"message": {"from": {"id": 999999}, "chat": {"id": 999999}, "text": "/cancel"}})
    svc.handle_update({"message": {"from": {"id": 999999}, "chat": {"id": 999999}, "text": "/run"}})
    svc.handle_update({
        "callback_query": {
            "id": "cb1",
            "from": {"id": 999999},
            "data": "cancel:2026-12-29",
            "message": {"chat": {"id": 999999}, "message_id": 1, "text": "Reminder"},
        }
    })
    assert db.is_purchase_cancelled("2026-12-29") is False
    assert cfg.schedule_enabled is True
    assert http.calls == []
    db.close()


def test_commands_and_inline_callbacks_control_schedule(tmp_path: Path) -> None:
    http = FakeTelegramHTTP()
    client = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY", http_fn=http)
    db = DatabaseManager(tmp_path / "bot.db")
    cfg = AppConfig(schedule_enabled=True, schedule_time="18:30", meal_type="lunch")
    uid = 777001
    svc = TelegramBotService(
        client=client,
        allowed_user_id=uid,
        config=cfg,
        db=db,
        run_purchase_fn=lambda *_a: type("R", (), {"status": "dry_run_ok", "message": "ok"})(),
        config_path=tmp_path / "cfg.json",
        now_fn=lambda: datetime(2026, 12, 28, 18, 0),
    )

    def send(cmd: str) -> None:
        svc.handle_update({"message": {"from": {"id": uid}, "chat": {"id": uid}, "text": cmd}})

    send("/meal both")
    assert cfg.meal_type == "both"
    send("/time 19:15")
    assert cfg.schedule_time == "19:15"
    send("/reminder 50")
    assert cfg.reminder_minutes_before == 50
    send("/reminder 0")
    assert cfg.reminder_minutes_before == 50  # invalid ignored
    send("/second5 on")
    assert cfg.second_reminder_5min is True
    send("/status")
    assert "Lunch & Dinner" in http.sent_messages()[-1]["text"]

    # Inline button cancel
    svc.handle_update({
        "callback_query": {
            "id": "cb_cancel",
            "from": {"id": uid},
            "data": "cancel:2026-12-29",
            "message": {"chat": {"id": uid}, "message_id": 42, "text": "Reminder"},
        }
    })
    assert db.is_purchase_cancelled("2026-12-29") is True
    send("/resume")
    assert db.is_purchase_cancelled("2026-12-29") is False

    # Inline button pause
    svc.handle_update({
        "callback_query": {
            "id": "cb_pause",
            "from": {"id": uid},
            "data": "pause",
            "message": {"chat": {"id": uid}, "message_id": 43, "text": "Reminder"},
        }
    })
    assert cfg.schedule_enabled is False
    send("/enable")
    assert cfg.schedule_enabled is True
    send("/history")
    assert "Recent Purchases" in http.sent_messages()[-1]["text"]
    db.close()


def test_scheduler_tick_reminders_execution_and_midnight_wrap(tmp_path: Path) -> None:
    http = FakeTelegramHTTP()
    client = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY", http_fn=http)
    db = DatabaseManager(tmp_path / "bot.db")
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="18:30",
        meal_type="both",
        reminder_minutes_before=10,
        second_reminder_5min=True,
    )
    runs: list[tuple[str, str | None]] = []

    def fake_run(_cfg: AppConfig, trigger: str, mode: str | None):
        runs.append((trigger, mode))
        return type("R", (), {"status": "success", "message": "Bought"})()

    svc = TelegramBotService(
        client=client,
        allowed_user_id=777001,
        config=cfg,
        db=db,
        run_purchase_fn=fake_run,
        config_path=tmp_path / "cfg.json",
    )

    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 19))
    assert len(http.sent_messages()) == 0
    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 20))
    assert len(http.sent_messages()) == 1
    assert "10 minutes" in http.sent_messages()[-1]["text"]
    # Repeated tick in same minute must NOT duplicate.
    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 20, 30))
    assert len(http.sent_messages()) == 1
    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 25))
    assert len(http.sent_messages()) == 2
    assert "5 minutes" in http.sent_messages()[-1]["text"]

    # Wait briefly for background thread started at 18:30 tick.
    import time

    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 30))
    for _ in range(20):
        if runs:
            break
        time.sleep(0.05)
    assert runs == [("scheduled", None)]
    # Repeated tick must NOT re-trigger.
    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 31))
    assert len(runs) == 1

    # Midnight wrap: 23:50 Sunday triggers 15m reminder for Monday 00:05.
    cfg.schedule_time = "00:05"
    cfg.reminder_minutes_before = 15
    cfg.second_reminder_5min = False
    before = len(http.sent_messages())
    svc.process_schedule_tick(datetime(2026, 12, 27, 23, 50))
    assert len(http.sent_messages()) == before + 1
    assert "2026-12-29" in http.sent_messages()[-1]["text"]  # Mon 2026-12-28 run buys 2026-12-29!
    db.close()


def test_server_check_env_validates_without_leaking(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    for k in ("PORTAL_USERNAME", "PORTAL_PASSWORD", "TELEGRAM_BOT_TOKEN", "TELEGRAM_ALLOWED_USER_ID"):
        monkeypatch.delenv(k, raising=False)
    assert server_main.main(["--check-env"]) == 1
    err = capsys.readouterr().err
    assert "PORTAL_PASSWORD" in err

    monkeypatch.setenv("PORTAL_USERNAME", "u@ruet.ac.bd")
    monkeypatch.setenv("PORTAL_PASSWORD", "super-secret-value")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:super-secret-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "777001")
    assert server_main.main(["--check-env"]) == 0
    out = capsys.readouterr().out
    assert "super-secret-value" not in out
    assert "super-secret-token" not in out
    assert "OK" in out


def test_buy_now_callback_security_and_one_tap_execution(tmp_path: Path) -> None:
    import time

    http = FakeTelegramHTTP()
    client = TelegramClient("123456:FAKE_TOKEN_FOR_TEST_ONLY", http_fn=http)
    db = DatabaseManager(tmp_path / "bot.db")
    cfg = AppConfig(
        schedule_enabled=True,
        schedule_time="18:30",
        meal_type="both",
        purchase_mode="semi_auto",
        auto_mode_confirmed=False,
    )
    seen: list[tuple[bool, str, str | None]] = []

    def fake_run(run_cfg: AppConfig, trigger: str, mode: str | None):
        seen.append((run_cfg.auto_mode_confirmed, trigger, mode))
        return type("R", (), {"status": "success", "message": "Bought immediately."})()

    uid = 777001
    svc = TelegramBotService(
        client=client,
        allowed_user_id=uid,
        config=cfg,
        db=db,
        run_purchase_fn=fake_run,
        config_path=tmp_path / "cfg.json",
        now_fn=lambda: datetime(2026, 12, 28, 18, 20),
    )

    # 1. Unauthorized tap MUST be silently ignored.
    svc.handle_update({
        "callback_query": {
            "id": "cb_bad",
            "from": {"id": 111},
            "data": "buy_now:2026-12-29",
            "message": {"chat": {"id": 111}, "message_id": 1, "text": "Reminder"},
        }
    })
    assert seen == []

    # 2. Stale date reminder MUST be rejected safely.
    svc.handle_update({
        "callback_query": {
            "id": "cb_stale",
            "from": {"id": uid},
            "data": "buy_now:2026-12-25",
            "message": {"chat": {"id": uid}, "message_id": 2, "text": "Old reminder"},
        }
    })
    assert seen == []

    # 3. Authorized Buy Now on current target meal date runs immediately with per-run confirmation ONLY.
    svc.handle_update({
        "callback_query": {
            "id": "cb_buy",
            "from": {"id": uid},
            "data": "buy_now:2026-12-29",
            "message": {"chat": {"id": uid}, "message_id": 3, "text": "Reminder"},
        }
    })
    for _ in range(20):
        if seen:
            break
        time.sleep(0.05)

    assert seen == [(True, "telegram_buy_now", "auto")]
    # Unattended config stays safely unconfirmed on disk/memory!
    assert cfg.auto_mode_confirmed is False
    assert cfg.purchase_mode == "semi_auto"

    # Scheduled tick at 18:30 must NOT double-run after Buy Now.
    svc.process_schedule_tick(datetime(2026, 12, 28, 18, 30))
    assert len(seen) == 1

    # Duplicate Buy Now after active purchase is recorded must be blocked.
    db.record_external_purchase(meal_date="2026-12-29", meal_type="both", price=80.0)
    svc.handle_update({
        "callback_query": {
            "id": "cb_buy_dup",
            "from": {"id": uid},
            "data": "buy_now:2026-12-29",
            "message": {"chat": {"id": uid}, "message_id": 4, "text": "Reminder"},
        }
    })
    assert len(seen) == 1
    db.close()
