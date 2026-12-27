"""End-to-end tests for dry-run, semi-auto, auto opt-in guard, verification, and retries."""

from __future__ import annotations

import threading
from datetime import date
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs

import pytest

from automation.purchase import run_automation
from config.settings import AppConfig, CredentialManager
from database.db_manager import DatabaseManager


class FakeKeyring:
    def __init__(self, pw: str = "secret-pass") -> None:
        self.pw = pw

    def get_password(self, service: str, username: str) -> str | None:
        return self.pw if username else None

    def set_password(self, service: str, username: str, password: str) -> None:
        self.pw = password

    def delete_password(self, service: str, username: str) -> None:
        self.pw = ""


class RecordingNotifier:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []

    def notify(self, event_type: str, title: str, message: str) -> None:
        self.events.append((event_type, title, message))


class MockFullPortalState:
    def __init__(self) -> None:
        self.balance = 200.0
        self.meal_date = date(2026, 12, 28)
        self.meal_date_label = "28 Dec 2026"
        self.purchased_meal: str | None = None
        self.reject_next_purchase: str | None = None
        self.transactions: list[dict] = []
        self.purchase_posts = 0
        self.valid_session = "sess-ok"
        self.dashboard_500_count = 0


def _render_portal(state: MockFullPortalState, path: str, alert: str = "") -> str:
    if path == "/login":
        return """<!doctype html><html><body>
          <form method="POST" action="/login">
            <input type="hidden" name="_token" value="t">
            <input type="email" id="email" name="email" required>
            <input type="password" id="password" name="password" required>
            <input type="checkbox" id="remember_me" name="remember">
            <button type="submit">Sign In to Portal</button>
          </form></body></html>"""

    if path == "/dashboard":
        tomorrow_txt = f"{state.purchased_meal} Purchased" if state.purchased_meal else "Not Purchased"
        return f"""<!doctype html><html><body>
          <aside id="layout-menu"><a href="/student/dining">Dining</a></aside>
          <div class="card"><div class="card-body"><div class="row text-center g-3">
            <div class="col-md-4"><p class="text-muted mb-1">Dining Wallet</p><p class="fw-bold fs-4 mb-0">৳{state.balance:.2f}</p></div>
            <div class="col-md-4"><p class="text-muted mb-1">Tomorrow's Meal</p><p class="fw-bold fs-6 mb-0">{tomorrow_txt}</p></div>
            <div class="col-md-4"><p class="text-muted mb-1">Next Hall Fee Due</p><p class="fw-bold fs-6 mb-0">All Paid</p></div>
          </div></div></div>
          <form method="POST" action="/logout"><button type="submit">Logout</button></form>
        </body></html>"""

    if path == "/student/dining":
        alert_html = f'<div class="alert alert-danger">{alert}</div>' if alert else ""
        summary_html = ""
        if state.purchased_meal:
            summary_html = f"<tr><td>{state.meal_date_label}</td><td>{state.purchased_meal}</td><td>1</td><td>1</td><td>Tk 40.00</td></tr>"
        return f"""<!doctype html><html><body>
          <aside id="layout-menu"><a href="/dashboard">Dashboard</a></aside>
          {alert_html}
          <div class="card"><div class="card-body">
            <h5>Dining Wallet</h5><h2 class="mb-2">Tk {state.balance:.2f}</h2>
            <p class="text-muted mb-3">Current meal rate: Tk 40.00 each</p>
          </div></div>
          <div class="card"><div class="card-body">
            <h5 class="card-title mb-0">Guest Coupon</h5>
            <form method="POST" action="/student/dining/guest-coupon">
              <input type="hidden" name="_token" value="g">
              <select id="guest_meal_type" name="meal_type"><option value="">Select</option><option value="lunch">Lunch</option></select>
              <button type="submit">Buy Guest Coupon</button>
            </form>
          </div></div>
          <div class="card"><div class="card-body">
            <h5 class="card-title mb-0">Purchase Next-Day Meal</h5>
            <div class="alert alert-secondary mb-3 small">Rule: You may purchase one regular meal token and one guest coupon for the same meal date.</div>
            <form method="POST" action="/student/dining/token">
              <input type="hidden" name="_token" value="r">
              <input type="text" class="form-control" value="{state.meal_date_label}" disabled>
              <select id="meal_type" name="meal_type" required>
                <option value="lunch">Lunch - Tk 40.00</option>
                <option value="dinner">Dinner - Tk 40.00</option>
                <option value="both">Lunch &amp; Dinner - Tk 80.00</option>
              </select>
              <button type="submit" class="btn btn-primary">Buy</button>
            </form>
          </div></div>
          <div class="card"><div class="card-body">
            <h5>Daily Meal Summary</h5>
            <table class="table">
              <thead><tr><th>DATE</th><th>MEAL TYPE</th><th>TOKENS</th><th>MEALS</th><th>TOTAL</th></tr></thead>
              <tbody>{summary_html}</tbody>
            </table>
          </div></div>
        </body></html>"""

    if path == "/student/dining/transactions":
        trs = "".join(
            f"<tr><td>{t['date']}</td><td>{t['type']}</td><td>{t['method']}</td>"
            f"<td>Tk {t['amount']:.2f}</td><td>{t['status']}</td>"
            f"<td>Tk {t['balance']:.2f}</td><td>{t['note']}</td></tr>"
            for t in state.transactions
        )
        return f"""<!doctype html><html><body>
          <aside id="layout-menu"><a href="/dashboard">Dashboard</a></aside>
          <table class="table">
            <thead><tr><th>DATE</th><th>TYPE</th><th>METHOD</th><th>AMOUNT</th><th>STATUS</th><th>BALANCE</th><th>NOTE</th></tr></thead>
            <tbody>{trs}</tbody>
          </table>
        </body></html>"""

    return "Not found"


@pytest.fixture()
def full_portal() -> Iterator[tuple[str, MockFullPortalState]]:
    state = MockFullPortalState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _authed(self) -> bool:
            c = SimpleCookie()
            c.load(self.headers.get("Cookie", ""))
            m = c.get("sid")
            return bool(m and m.value == state.valid_session)

        def _html(self, body: str, status: int = 200) -> None:
            enc = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(enc)))
            self.end_headers()
            self.wfile.write(enc)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/login":
                self._html(_render_portal(state, "/login"))
                return
            if self.path == "/dashboard" and state.dashboard_500_count > 0:
                state.dashboard_500_count -= 1
                self._html("Server Error", status=500)
                return
            if not self._authed():
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            self._html(_render_portal(state, self.path))

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            data = parse_qs(self.rfile.read(length).decode("utf-8"))
            if self.path == "/login":
                self.send_response(302)
                self.send_header("Set-Cookie", f"sid={state.valid_session}; Path=/; HttpOnly")
                self.send_header("Location", "/dashboard")
                self.end_headers()
                return
            if self.path == "/student/dining/token":
                state.purchase_posts += 1
                if state.reject_next_purchase:
                    msg = state.reject_next_purchase
                    state.reject_next_purchase = None
                    self._html(_render_portal(state, "/student/dining", alert=msg))
                    return
                meal = (data.get("meal_type") or ["lunch"])[0]
                price = 80.0 if meal == "both" else 40.0
                state.balance -= price
                state.purchased_meal = "Lunch & Dinner" if meal == "both" else meal.title()
                state.transactions.insert(
                    0,
                    {
                        "date": "27 Dec 2026",
                        "type": "Deduction",
                        "method": "Wallet",
                        "amount": price,
                        "status": "Completed",
                        "balance": state.balance,
                        "note": f"Meal token purchase for {state.meal_date.isoformat()}",
                    },
                )
                self.send_response(302)
                self.send_header("Location", "/student/dining")
                self.end_headers()
                return
            self._html("Not found", status=404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def _cfg(base_url: str, **overrides) -> AppConfig:
    defaults = dict(
        base_url=base_url,
        username="student@ruet.ac.bd",
        meal_type="lunch",
        headless=True,
        retry_delay_seconds=1,
        max_retries=2,
    )
    defaults.update(overrides)
    return AppConfig(**defaults)


def test_dry_run_and_semi_auto_never_submit(
    full_portal: tuple[str, MockFullPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = full_portal
    db = DatabaseManager(tmp_path / "db.sqlite")
    creds = CredentialManager(backend=FakeKeyring())
    notifier = RecordingNotifier()
    cfg = _cfg(base_url)

    # Bypass HTTPS check in AppConfig.validate() via monkeypatch? No, run_automation validates;
    # so test with monkeypatch? Let's temporarily permit http for localhost inside this test.
    cfg.validate = lambda: None  # type: ignore[method-assign]

    res_dry = run_automation(
        cfg, db, creds,
        notifier=notifier,
        mode_override="dry_run",
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res_dry.status == "dry_run_ok"
    assert state.purchase_posts == 0

    res_semi = run_automation(
        cfg, db, creds,
        notifier=notifier,
        mode_override="semi_auto",
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
        hold_for_manual_approval=False,
    )
    assert res_semi.status == "awaiting_confirmation"
    assert state.purchase_posts == 0
    assert any(e[0] == "awaiting_confirmation" for e in notifier.events)


def test_auto_mode_requires_explicit_confirmation(
    full_portal: tuple[str, MockFullPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = full_portal
    db = DatabaseManager(tmp_path / "db.sqlite")
    creds = CredentialManager(backend=FakeKeyring())
    cfg = _cfg(base_url, purchase_mode="auto", auto_mode_confirmed=False)
    cfg.validate = lambda: None  # type: ignore[method-assign]

    res = run_automation(
        cfg, db, creds,
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res.status == "cancelled"
    assert state.purchase_posts == 0


def test_auto_purchase_verifies_and_blocks_duplicate_and_retries_transient_500(
    full_portal: tuple[str, MockFullPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = full_portal
    state.dashboard_500_count = 1  # simulate one transient outage before succeeding
    db = DatabaseManager(tmp_path / "db.sqlite")
    creds = CredentialManager(backend=FakeKeyring())
    notifier = RecordingNotifier()
    cfg = _cfg(base_url, purchase_mode="auto", auto_mode_confirmed=True, meal_type="both")
    cfg.validate = lambda: None  # type: ignore[method-assign]

    res1 = run_automation(
        cfg, db, creds,
        notifier=notifier,
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res1.status == "success"
    assert res1.attempts == 2
    assert res1.wallet_balance_after == 120.0
    assert state.purchase_posts == 1
    assert any(e[0] == "success" for e in notifier.events)

    # Running a second time MUST be blocked locally without posting again!
    res2 = run_automation(
        cfg, db, creds,
        notifier=notifier,
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res2.status == "skipped_duplicate"
    assert state.purchase_posts == 1
    assert any(e[0] == "duplicate" for e in notifier.events)


def test_portal_rejection_releases_lock_and_external_purchase_blocks_duplicate(
    full_portal: tuple[str, MockFullPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = full_portal
    state.reject_next_purchase = "Cutoff time expired for meal purchase."
    db = DatabaseManager(tmp_path / "db.sqlite")
    creds = CredentialManager(backend=FakeKeyring())
    cfg = _cfg(base_url, purchase_mode="auto", auto_mode_confirmed=True)
    cfg.validate = lambda: None  # type: ignore[method-assign]

    res_fail = run_automation(
        cfg, db, creds,
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res_fail.status == "payment_failed"
    assert db.has_active_purchase(state.meal_date.isoformat()) is False

    # Simulate student buying manually outside the app (visible in transaction history only).
    state.transactions.insert(
        0,
        {
            "date": "27 Dec 2026",
            "type": "Deduction",
            "method": "Wallet",
            "amount": 40.0,
            "status": "Completed",
            "balance": 160.0,
            "note": f"Meal token purchase for {state.meal_date.isoformat()}",
        },
    )
    res_dup = run_automation(
        cfg, db, creds,
        target_date_override=state.meal_date,
        storage_state_path=tmp_path / "s.json",
    )
    assert res_dup.status == "skipped_duplicate"
    assert state.purchase_posts == 1  # only the rejected attempt, never a second post
