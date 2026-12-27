"""Tests for /dashboard & /student/dining parsing, meal selection, and dry-run safety."""

from __future__ import annotations

import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator

import pytest

from automation.browser import BrowserSession
from automation.meal_selector import (
    DateMismatchError,
    InsufficientBalanceError,
    TokenUnavailableError,
    parse_amount,
    parse_portal_date,
    prepare_meal_selection,
)
from config.settings import AppConfig, PORTAL_SELECTORS


def _build_dashboard_html(wallet: str, tomorrow_status: str) -> str:
    return f"""<!doctype html>
<html><body>
  <aside id="layout-menu"><a href="/student/dining">Dining</a></aside>
  <div class="card"><div class="card-body">
    <div class="row text-center g-3">
      <div class="col-md-4"><p class="text-muted mb-1">Dining Wallet</p><p class="fw-bold fs-4 mb-0">{wallet}</p></div>
      <div class="col-md-4"><p class="text-muted mb-1">Tomorrow's Meal</p><p class="fw-bold fs-6 mb-0">{tomorrow_status}</p></div>
      <div class="col-md-4"><p class="text-muted mb-1">Next Hall Fee Due</p><p class="fw-bold fs-6 mb-0">All Paid</p></div>
    </div>
  </div></div>
  <form method="POST" action="/logout"><button type="submit">Logout</button></form>
</body></html>"""


def _build_dining_html(
    *,
    wallet: str = "Tk 200.00",
    meal_date: str = "28 Dec 2026",
    summary_rows: str = "",
    buy_disabled: bool = False,
    already_notice: str = "",
) -> str:
    disabled_attr = "disabled" if buy_disabled else ""
    return f"""<!doctype html>
<html><body>
  <aside id="layout-menu"><a href="/dashboard">Dashboard</a></aside>
  <!-- Tricky Guest Coupon card placed FIRST with buggy label[for="meal_type"]! -->
  <div class="card"><div class="card-body">
    <h5 class="card-title mb-0">Guest Coupon</h5>
    <form method="POST" action="https://students.ruet.ac.bd/student/dining/guest-coupon">
      <input type="hidden" name="_token" value="guest-csrf">
      <label class="form-label" for="meal_type">Meal Type</label>
      <select id="guest_meal_type" name="meal_type" class="form-select" required>
        <option value="">Select a meal</option>
        <option value="lunch">Lunch</option>
        <option value="dinner">Dinner</option>
        <option value="both">Both</option>
      </select>
      <button type="submit" class="btn btn-success">Buy Guest Coupon</button>
    </form>
  </div></div>

  <div class="card h-100"><div class="card-body">
    <h5>Dining Wallet <span class="badge bg-label-primary">Student</span></h5>
    <h2 class="mb-2">{wallet}</h2>
    <p class="text-muted mb-3">Current meal rate: Tk 40.00 each</p>
  </div></div>

  <div class="card"><div class="card-body">
    <h5 class="card-title mb-0">Purchase Next-Day Meal</h5>
    {already_notice}
    <form method="POST" action="https://students.ruet.ac.bd/student/dining/token">
      <input type="hidden" name="_token" value="regular-csrf">
      <input type="text" class="form-control" value="{meal_date}" disabled>
      <label for="meal_type">Meal Selection</label>
      <select id="meal_type" name="meal_type" class="form-select" required>
        <option value="lunch" selected>Lunch - Tk 40.00</option>
        <option value="dinner">Dinner - Tk 40.00</option>
        <option value="both">Lunch &amp; Dinner - Tk 80.00</option>
      </select>
      <button type="submit" class="btn btn-primary" {disabled_attr}>Buy</button>
    </form>
  </div></div>

  <div class="card"><div class="card-body">
    <h5 class="card-title mb-0">Daily Meal Summary</h5>
    <table class="table">
      <thead><tr><th>DATE</th><th>MEAL TYPE</th><th>TOKENS</th><th>MEALS</th><th>TOTAL</th></tr></thead>
      <tbody>{summary_rows}</tbody>
    </table>
  </div></div>
</body></html>"""


class MockDiningState:
    def __init__(self) -> None:
        self.wallet_dashboard = "৳200.00"
        self.wallet_dining = "Tk 200.00"
        self.tomorrow_status = "Not Purchased"
        self.meal_date = "28 Dec 2026"
        self.summary_rows = "<tr><td>27 Dec 2026</td><td>Lunch</td><td>1</td><td>1</td><td>Tk 40.00</td></tr>"
        self.buy_disabled = False
        self.already_notice = ""
        self.purchase_posts = 0


@pytest.fixture()
def mock_dining() -> Iterator[tuple[str, MockDiningState]]:
    state = MockDiningState()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/dashboard":
                body = _build_dashboard_html(state.wallet_dashboard, state.tomorrow_status)
            elif self.path == "/student/dining":
                body = _build_dining_html(
                    wallet=state.wallet_dining,
                    meal_date=state.meal_date,
                    summary_rows=state.summary_rows,
                    buy_disabled=state.buy_disabled,
                    already_notice=state.already_notice,
                )
            else:
                self.send_response(404)
                self.end_headers()
                return
            encoded = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_POST(self) -> None:  # noqa: N802
            if "dining/token" in self.path or "guest-coupon" in self.path:
                state.purchase_posts += 1
            self.send_response(200)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    host, port = server.server_address
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def test_parsers() -> None:
    assert parse_amount("Tk 40.00") == 40.0
    assert parse_amount("৳1,250.50") == 1250.5
    assert parse_amount("Lunch & Dinner - Tk 80.00") == 80.0
    assert parse_amount("No price") is None
    assert parse_portal_date("28 Dec 2026") == date(2026, 12, 28)
    assert parse_portal_date("Meal token purchase for 2026-12-29") == date(2026, 12, 29)
    assert parse_portal_date("invalid") is None


def test_selection_targets_regular_form_only_and_never_submits(
    mock_dining: tuple[str, MockDiningState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_dining
    cfg = AppConfig(base_url=base_url, meal_type="both", headless=True)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        plan = prepare_meal_selection(
            session.page,
            cfg,
            expected_date=date(2026, 12, 28),
        )
        assert plan.already_purchased is False
        assert plan.meal_date == date(2026, 12, 28)
        assert plan.meal_type == "both"
        assert plan.price == 80.0
        assert plan.wallet_balance == 200.0
        assert session.page.locator(PORTAL_SELECTORS["regular_token_meal_select"]).input_value() == "both"
        # Guest coupon dropdown MUST stay untouched!
        assert session.page.locator("#guest_meal_type").input_value() == ""
        assert state.purchase_posts == 0


def test_insufficient_balance_and_unavailable_and_date_mismatch(
    mock_dining: tuple[str, MockDiningState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_dining
    cfg = AppConfig(base_url=base_url, meal_type="both", headless=True)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        state.wallet_dashboard = "৳50.00"
        state.wallet_dining = "Tk 50.00"
        with pytest.raises(InsufficientBalanceError, match="Tk 50.00"):
            prepare_meal_selection(session.page, cfg, expected_date=date(2026, 12, 28))

        state.wallet_dashboard = "৳200.00"
        state.wallet_dining = "Tk 200.00"
        state.buy_disabled = True
        with pytest.raises(TokenUnavailableError, match="disabled"):
            prepare_meal_selection(session.page, cfg, expected_date=date(2026, 12, 28))

        state.buy_disabled = False
        with pytest.raises(DateMismatchError, match="2026-12-28"):
            prepare_meal_selection(session.page, cfg, expected_date=date(2026, 12, 29))


def test_duplicate_detection_from_summary_table_and_dashboard(
    mock_dining: tuple[str, MockDiningState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_dining
    cfg = AppConfig(base_url=base_url, meal_type="lunch", headless=True)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        state.summary_rows = (
            "<tr><td>28 Dec 2026</td><td>Lunch</td><td>1</td><td>1</td><td>Tk 40.00</td></tr>"
        )
        plan = prepare_meal_selection(session.page, cfg, expected_date=date(2026, 12, 28))
        assert plan.already_purchased is True
        assert "Daily Meal Summary" in (plan.already_purchased_reason or "")

        state.summary_rows = ""
        state.tomorrow_status = "Lunch Purchased"
        plan2 = prepare_meal_selection(session.page, cfg, expected_date=date(2026, 12, 28))
        assert plan2.already_purchased is True
        assert "Dashboard" in (plan2.already_purchased_reason or "")
        assert state.purchase_posts == 0
