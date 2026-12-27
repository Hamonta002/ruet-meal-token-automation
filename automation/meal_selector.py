"""Dining page inspection, meal selection, price/balance checks, and duplicate detection."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from playwright.sync_api import Page

from automation.login import (
    detect_security_challenge,
    is_login_page,
    navigate_checked,
    SecurityChallengeError,
    SessionExpiredError,
    SiteUnavailableError,
)
from config.settings import AppConfig, PORTAL_SELECTORS, compute_target_meal_date

logger = logging.getLogger("meal_token_automation.meal_selector")

_AMOUNT_RE = re.compile(r"(?:Tk\.?|BDT|৳)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DMY_MONTH_RE = re.compile(r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b")


class MealSelectionError(RuntimeError):
    """Base exception for dining page parsing and meal selection failures."""


class TokenUnavailableError(MealSelectionError):
    """Raised when the purchase form, meal option, or Buy button is unavailable/disabled."""


class InsufficientBalanceError(MealSelectionError):
    """Raised when the Dining Wallet balance is lower than the selected meal price."""


class DateMismatchError(MealSelectionError):
    """Raised when the portal's next-day date does not match the expected meal date."""


class AlreadyPurchasedError(MealSelectionError):
    """Raised when the portal indicates a regular meal token already exists for target date."""


@dataclass
class MealOption:
    """Single meal option inside the regular Purchase Next-Day Meal select."""

    value: str
    label: str
    price: float | None
    disabled: bool


@dataclass
class DashboardSnapshot:
    """Summary values read from /dashboard."""

    wallet_balance: float | None
    tomorrows_meal_status: str | None
    next_hall_fee_due: str | None

    @property
    def indicates_already_purchased(self) -> bool:
        if not self.tomorrows_meal_status:
            return False
        normalized = self.tomorrows_meal_status.strip().lower()
        if not normalized or "not purchased" in normalized or "no meal" in normalized:
            return False
        return True


@dataclass
class DiningPageSnapshot:
    """Structured state parsed from /student/dining (read-only)."""

    wallet_balance: float | None
    meal_rate: float | None
    portal_meal_date: date | None
    portal_meal_date_raw: str | None
    form_present: bool
    submit_enabled: bool
    options: list[MealOption] = field(default_factory=list)
    summary_rows: list[dict[str, str]] = field(default_factory=list)
    barcode_present: bool = False
    already_purchased_hint: str | None = None
    has_csrf_token: bool = False

    def find_option(self, meal_type: str) -> MealOption | None:
        target = meal_type.strip().lower()
        for opt in self.options:
            if opt.value.strip().lower() == target:
                return opt
        return None

    def summary_has_date(self, target_date: date) -> dict[str, str] | None:
        """Return the matching Daily Meal Summary row if `target_date` already appears."""
        for row in self.summary_rows:
            parsed = parse_portal_date(row.get("date", ""))
            if parsed == target_date:
                return row
        return None


@dataclass
class SelectionPlan:
    """Validated purchase preparation result (ready for dry-run, semi-auto, or auto)."""

    meal_date: date
    meal_type: str
    meal_label: str
    price: float
    wallet_balance: float | None
    dashboard_status: str | None
    submit_enabled: bool
    already_purchased: bool
    already_purchased_reason: str | None = None
    warnings: list[str] = field(default_factory=list)


def parse_amount(text: str | None) -> float | None:
    """Parse a currency string such as 'Tk 40.00' or '৳1,250.00' into a float."""
    if not text:
        return None
    match = _AMOUNT_RE.search(text)
    if not match:
        return None
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def parse_portal_date(text: str | None) -> date | None:
    """Parse portal date strings like '28 Dec 2026' or '2026-12-28' into a date object."""
    if not text:
        return None
    cleaned = " ".join(text.strip().split())
    iso_match = _ISO_DATE_RE.search(cleaned)
    if iso_match:
        try:
            return date.fromisoformat(iso_match.group(1))
        except ValueError:
            pass
    dmy_match = _DMY_MONTH_RE.search(cleaned)
    if dmy_match:
        token = dmy_match.group(1)
        for fmt in ("%d %b %Y", "%d %B %Y"):
            try:
                return datetime.strptime(token, fmt).date()
            except ValueError:
                continue
    return None


def read_dashboard_snapshot(page: Page, config: AppConfig) -> DashboardSnapshot:
    """Read Dining Wallet, Tomorrow's Meal, and Hall Fee summary from /dashboard."""
    dashboard_url = config.portal_url("dashboard")
    navigate_checked(page, dashboard_url, config.navigation_timeout_ms)
    _assert_authenticated_no_challenge(page)

    data: dict[str, str] = page.evaluate(
        """(selector) => {
          const out = {};
          for (const col of document.querySelectorAll(selector)) {
            const labelEl = col.querySelector('p.text-muted');
            const valueEl = col.querySelector('p.fw-bold');
            const label = labelEl ? labelEl.innerText.trim().toLowerCase() : '';
            const val = valueEl ? valueEl.innerText.trim() : '';
            if (label.includes('dining wallet')) out.wallet = val;
            else if (label.includes('tomorrow')) out.tomorrow = val;
            else if (label.includes('hall fee')) out.hall_fee = val;
          }
          return out;
        }""",
        PORTAL_SELECTORS["dashboard_summary_cards"],
    )
    return DashboardSnapshot(
        wallet_balance=parse_amount(data.get("wallet")),
        tomorrows_meal_status=data.get("tomorrow") or None,
        next_hall_fee_due=data.get("hall_fee") or None,
    )


def _assert_authenticated_no_challenge(page: Page) -> None:
    challenge = detect_security_challenge(page)
    if challenge:
        raise SecurityChallengeError(
            f"{challenge} detected on portal. Manual action required; automation will not bypass it."
        )
    if is_login_page(page):
        raise SessionExpiredError("Session expired while navigating the portal; redirected to login.")


def navigate_to_dining(page: Page, config: AppConfig) -> None:
    """Navigate to /student/dining and validate session and absence of security challenges."""
    dining_url = config.portal_url("dining")
    logger.info("Navigating to Dining Management: %s", dining_url)
    navigate_checked(page, dining_url, config.navigation_timeout_ms)
    _assert_authenticated_no_challenge(page)


def read_dining_snapshot(page: Page) -> DiningPageSnapshot:
    """Inspect /student/dining DOM strictly scoped away from Guest Coupon/Transfer/Recharge forms."""
    raw: dict[str, Any] = page.evaluate(
        """(selectors) => {
          const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

          // Find Dining Wallet card by heading rather than trusting card index.
          let walletText = null;
          let mealRateText = null;
          for (const card of document.querySelectorAll('.card')) {
            const h5 = card.querySelector('h5');
            if (h5 && clean(h5.innerText).toLowerCase().includes('dining wallet')) {
              const h2 = card.querySelector('h2');
              walletText = h2 ? clean(h2.innerText) : null;
              for (const p of card.querySelectorAll('p')) {
                const txt = clean(p.innerText);
                if (txt.toLowerCase().includes('meal rate')) {
                  mealRateText = txt;
                  break;
                }
              }
              break;
            }
          }

          // Strictly scope to the regular meal token form.
          const form = document.querySelector(selectors.regular_token_form);
          let dateRaw = null;
          let options = [];
          let submitEnabled = false;
          let hasCsrf = false;
          if (form) {
            const dateInput = form.querySelector('input[type="text"][disabled]');
            dateRaw = dateInput ? clean(dateInput.value) : null;
            const csrfInput = form.querySelector('input[name="_token"]');
            hasCsrf = Boolean(csrfInput && csrfInput.value);
            const sel = form.querySelector('select#meal_type[name="meal_type"]') || form.querySelector('select[name="meal_type"]');
            if (sel) {
              options = Array.from(sel.options).map(o => ({
                value: o.value,
                label: clean(o.textContent),
                disabled: o.disabled || sel.disabled,
              }));
            }
            const btn = form.querySelector('button[type="submit"]');
            submitEnabled = Boolean(btn && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true');
          }

          // Check "Purchase Next-Day Meal" card text for already-purchased notices.
          let alreadyHint = null;
          for (const card of document.querySelectorAll('.card')) {
            const title = card.querySelector('h5, .card-title');
            if (title && clean(title.innerText).toLowerCase().includes('purchase next-day meal')) {
              const txt = clean(card.innerText);
              if (/already\\s+(purchased|bought|booked)|token\\s+(already\\s+)?purchased/i.test(txt)) {
                alreadyHint = txt.slice(0, 220);
              }
              break;
            }
          }

          // Find Daily Meal Summary table by matching headers.
          const summaryRows = [];
          for (const table of document.querySelectorAll('table')) {
            const headers = Array.from(table.querySelectorAll('thead th')).map(th => clean(th.innerText).toLowerCase());
            const dateIdx = headers.indexOf('date');
            const mealIdx = headers.indexOf('meal type');
            const tokensIdx = headers.indexOf('tokens');
            const mealsIdx = headers.indexOf('meals');
            const totalIdx = headers.indexOf('total');
            if (dateIdx !== -1 && mealIdx !== -1 && tokensIdx !== -1) {
              for (const tr of table.querySelectorAll('tbody tr')) {
                const cells = Array.from(tr.querySelectorAll('td')).map(td => clean(td.innerText));
                if (cells.length >= 2) {
                  summaryRows.push({
                    date: cells[dateIdx] || '',
                    meal_type: mealIdx !== -1 ? (cells[mealIdx] || '') : '',
                    tokens: tokensIdx !== -1 ? (cells[tokensIdx] || '') : '',
                    meals: mealsIdx !== -1 ? (cells[mealsIdx] || '') : '',
                    total: totalIdx !== -1 ? (cells[totalIdx] || '') : '',
                  });
                }
              }
              break;
            }
          }

          // Check whether a meal token barcode element exists (never read or log the raw value!).
          const barcodeImgs = document.querySelectorAll(selectors.token_barcode_img);
          const barcodePresent = barcodeImgs.length > 0;

          return {
            walletText,
            mealRateText,
            formPresent: Boolean(form),
            dateRaw,
            options,
            submitEnabled,
            hasCsrf,
            summaryRows,
            barcodePresent,
            alreadyHint,
          };
        }""",
        PORTAL_SELECTORS,
    )

    options = [
        MealOption(
            value=str(o.get("value", "")),
            label=str(o.get("label", "")),
            price=parse_amount(str(o.get("label", ""))),
            disabled=bool(o.get("disabled", False)),
        )
        for o in raw.get("options", [])
    ]

    return DiningPageSnapshot(
        wallet_balance=parse_amount(raw.get("walletText")),
        meal_rate=parse_amount(raw.get("mealRateText")),
        portal_meal_date=parse_portal_date(raw.get("dateRaw")),
        portal_meal_date_raw=raw.get("dateRaw") or None,
        form_present=bool(raw.get("formPresent")),
        submit_enabled=bool(raw.get("submitEnabled")),
        options=options,
        summary_rows=list(raw.get("summaryRows", [])),
        barcode_present=bool(raw.get("barcodePresent")),
        already_purchased_hint=raw.get("alreadyHint") or None,
        has_csrf_token=bool(raw.get("hasCsrf")),
    )


def prepare_meal_selection(
    page: Page,
    config: AppConfig,
    *,
    expected_date: date | None = None,
    dashboard_snapshot: DashboardSnapshot | None = None,
    enforce_exact_date: bool = True,
) -> SelectionPlan:
    """Navigate to /student/dining, validate availability/date/balance, and select the configured meal.

    NEVER clicks the Buy/submit button.
    """
    target_date = expected_date if expected_date is not None else compute_target_meal_date()
    if dashboard_snapshot is None:
        dashboard_snapshot = read_dashboard_snapshot(page, config)

    navigate_to_dining(page, config)
    snap = read_dining_snapshot(page)

    warnings: list[str] = []
    # Check duplicate/already-purchased signals before interacting with the purchase form.
    summary_match = snap.summary_has_date(target_date)
    if summary_match:
        return _already_purchased_plan(
            target_date,
            config.meal_type,
            snap,
            dashboard_snapshot,
            f"Daily Meal Summary already lists a token for {target_date.isoformat()} ({summary_match.get('meal_type', 'unknown')}).",
        )
    if snap.already_purchased_hint:
        return _already_purchased_plan(
            target_date,
            config.meal_type,
            snap,
            dashboard_snapshot,
            f"Portal notice indicates meal already purchased: {snap.already_purchased_hint}",
        )
    if dashboard_snapshot.indicates_already_purchased:
        return _already_purchased_plan(
            target_date,
            config.meal_type,
            snap,
            dashboard_snapshot,
            f"Dashboard shows Tomorrow's Meal as '{dashboard_snapshot.tomorrows_meal_status}'.",
        )

    if not snap.form_present:
        raise TokenUnavailableError(
            "Regular meal token purchase form ('Purchase Next-Day Meal') was not found on /student/dining."
        )

    if not snap.has_csrf_token:
        raise SiteUnavailableError("Regular meal purchase form is missing its CSRF _token field.")

    if snap.portal_meal_date is None:
        raise MealSelectionError(
            f"Could not parse the portal purchase date field (raw value: {snap.portal_meal_date_raw!r})."
        )

    if enforce_exact_date and snap.portal_meal_date != target_date:
        raise DateMismatchError(
            f"Portal purchase date is {snap.portal_meal_date.isoformat()}, "
            f"which does not match expected next-day date {target_date.isoformat()}."
        )

    option = snap.find_option(config.meal_type)
    if option is None:
        available = ", ".join(o.value for o in snap.options) or "none"
        raise TokenUnavailableError(
            f"Configured meal '{config.meal_type}' is not available (available options: {available})."
        )

    if option.disabled:
        raise TokenUnavailableError(
            f"Meal option '{option.label}' is currently disabled on the portal."
        )

    if not snap.submit_enabled:
        raise TokenUnavailableError(
            "The regular meal token 'Buy' button is currently disabled or unavailable."
        )

    price = option.price
    if price is None and snap.meal_rate is not None:
        multiplier = 2.0 if config.meal_type == "both" else 1.0
        price = snap.meal_rate * multiplier
        warnings.append(f"Option label had no explicit price; derived Tk {price:.2f} from meal rate.")
    if price is None:
        raise MealSelectionError(
            f"Could not determine displayed price for meal option '{option.label}'."
        )

    wallet_balance = snap.wallet_balance if snap.wallet_balance is not None else dashboard_snapshot.wallet_balance
    if wallet_balance is None:
        warnings.append("Could not read Dining Wallet balance from portal.")
    elif wallet_balance < price:
        raise InsufficientBalanceError(
            f"Insufficient Dining Wallet balance: Tk {wallet_balance:.2f} available, "
            f"but '{option.label}' costs Tk {price:.2f}."
        )

    # Strictly select inside the regular meal token form (never Guest Coupon!).
    meal_select = page.locator(PORTAL_SELECTORS["regular_token_meal_select"])
    if meal_select.count() != 1:
        raise SiteUnavailableError(
            f"Expected exactly 1 regular meal select element, found {meal_select.count()}."
        )

    meal_select.select_option(value=option.value)
    selected_value = meal_select.input_value()
    if selected_value != option.value:
        raise MealSelectionError(
            f"Meal selection verification failed: expected '{option.value}', got '{selected_value}'."
        )

    logger.info(
        "Prepared meal selection: date=%s, meal=%s (%s), price=Tk %.2f, wallet=%s",
        snap.portal_meal_date.isoformat(),
        option.value,
        option.label,
        price,
        f"Tk {wallet_balance:.2f}" if wallet_balance is not None else "unknown",
    )

    return SelectionPlan(
        meal_date=snap.portal_meal_date,
        meal_type=option.value,
        meal_label=option.label,
        price=price,
        wallet_balance=wallet_balance,
        dashboard_status=dashboard_snapshot.tomorrows_meal_status,
        submit_enabled=snap.submit_enabled,
        already_purchased=False,
        warnings=warnings,
    )


def _already_purchased_plan(
    target_date: date,
    meal_type: str,
    snap: DiningPageSnapshot,
    dashboard_snapshot: DashboardSnapshot,
    reason: str,
) -> SelectionPlan:
    logger.info("Duplicate check triggered on portal: %s", reason)
    return SelectionPlan(
        meal_date=snap.portal_meal_date or target_date,
        meal_type=meal_type,
        meal_label=meal_type.title(),
        price=0.0,
        wallet_balance=snap.wallet_balance if snap.wallet_balance is not None else dashboard_snapshot.wallet_balance,
        dashboard_status=dashboard_snapshot.tomorrows_meal_status,
        submit_enabled=False,
        already_purchased=True,
        already_purchased_reason=reason,
    )
