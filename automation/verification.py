"""Portal transaction history sync and post-purchase verification."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from playwright.sync_api import Page

from automation.login import (
    SecurityChallengeError,
    SessionExpiredError,
    detect_security_challenge,
    is_login_page,
    navigate_checked,
)
from automation.meal_selector import (
    parse_amount,
    parse_portal_date,
    read_dashboard_snapshot,
    read_dining_snapshot,
    navigate_to_dining,
)
from config.settings import AppConfig
from database.db_manager import DatabaseManager

logger = logging.getLogger("meal_token_automation.verification")

_COMPLETED_STATUSES: set[str] = {"completed", "approved", "success", "paid"}
_PENDING_STATUSES: set[str] = {"pending", "processing"}
_FAILED_STATUSES: set[str] = {"failed", "rejected", "cancelled", "canceled"}
_MEAL_TOKEN_NOTE_RE = re.compile(r"meal\s+token", re.IGNORECASE)


@dataclass
class VerificationResult:
    """Result of cross-checking portal records for a meal date."""

    verified: bool
    pending: bool
    evidence: list[str] = field(default_factory=list)
    wallet_balance_after: float | None = None
    portal_reference: str | None = None
    matched_tx: dict[str, Any] | None = None
    summary_row: dict[str, str] | None = None
    barcode_present: bool = False


def fetch_portal_transactions(page: Page, config: AppConfig) -> list[dict[str, Any]]:
    """Read /student/dining/transactions table (GET only; safe and side-effect free)."""
    tx_url = config.portal_url("dining_transactions")
    logger.info("Reading dining transaction history: %s", tx_url)
    navigate_checked(page, tx_url, config.navigation_timeout_ms)

    challenge = detect_security_challenge(page)
    if challenge:
        raise SecurityChallengeError(
            f"{challenge} detected on transactions page. Manual action required."
        )
    if is_login_page(page):
        raise SessionExpiredError("Session expired while loading transaction history.")

    rows: list[dict[str, str]] = page.evaluate(
        """() => {
          const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
          for (const table of document.querySelectorAll('table')) {
            const headers = Array.from(table.querySelectorAll('thead th')).map(th => clean(th.innerText).toLowerCase());
            const dateIdx = headers.indexOf('date');
            const typeIdx = headers.indexOf('type');
            const methodIdx = headers.indexOf('method');
            const amountIdx = headers.indexOf('amount');
            const statusIdx = headers.indexOf('status');
            const balanceIdx = headers.indexOf('balance');
            const noteIdx = headers.indexOf('note');
            if (dateIdx !== -1 && typeIdx !== -1 && statusIdx !== -1) {
              const out = [];
              for (const tr of table.querySelectorAll('tbody tr')) {
                const cells = Array.from(tr.querySelectorAll('td')).map(td => clean(td.innerText));
                if (cells.length < 3) continue;
                out.push({
                  tx_date: dateIdx !== -1 ? (cells[dateIdx] || '') : '',
                  tx_type: typeIdx !== -1 ? (cells[typeIdx] || '') : '',
                  method: methodIdx !== -1 ? (cells[methodIdx] || '') : '',
                  amount: amountIdx !== -1 ? (cells[amountIdx] || '') : '',
                  status: statusIdx !== -1 ? (cells[statusIdx] || '') : '',
                  balance: balanceIdx !== -1 ? (cells[balanceIdx] || '') : '',
                  note: noteIdx !== -1 ? (cells[noteIdx] || '') : '',
                });
              }
              return out;
            }
          }
          return [];
        }"""
    )

    parsed: list[dict[str, Any]] = []
    for row in rows:
        note = row.get("note", "")
        extracted_date = parse_portal_date(note) if _MEAL_TOKEN_NOTE_RE.search(note) else None
        parsed.append(
            {
                "tx_date": row.get("tx_date", ""),
                "tx_type": row.get("tx_type", ""),
                "method": row.get("method", ""),
                "amount": parse_amount(row.get("amount")),
                "status": row.get("status", ""),
                "balance_after": parse_amount(row.get("balance")),
                "note": note,
                "extracted_meal_date": extracted_date.isoformat() if extracted_date else None,
            }
        )
    return parsed


def sync_portal_history(
    page: Page,
    config: AppConfig,
    db: DatabaseManager,
) -> list[dict[str, Any]]:
    """Fetch portal transactions, cache them in SQLite, and register external meal purchases."""
    txs = fetch_portal_transactions(page, config)
    if txs:
        inserted = db.upsert_portal_transactions(txs)
        logger.info("Synced %d portal transactions (%d new).", len(txs), inserted)
        for tx in txs:
            meal_date_iso = tx.get("extracted_meal_date")
            tx_type = (tx.get("tx_type") or "").lower()
            status = (tx.get("status") or "").lower()
            if meal_date_iso and "deduction" in tx_type and status in _COMPLETED_STATUSES:
                db.record_external_purchase(
                    meal_date=meal_date_iso,
                    meal_type="unknown",
                    price=tx.get("amount"),
                    portal_reference=tx.get("note") or None,
                    wallet_balance_after=tx.get("balance_after"),
                    raw_note=tx.get("note") or None,
                )
    return txs


def find_matching_meal_transaction(
    transactions: list[dict[str, Any]],
    meal_date: date,
) -> dict[str, Any] | None:
    """Return the first meal-token deduction transaction matching `meal_date`."""
    target_iso = meal_date.isoformat()
    for tx in transactions:
        tx_type = (tx.get("tx_type") or "").lower()
        note = tx.get("note") or ""
        if "deduction" not in tx_type:
            continue
        if tx.get("extracted_meal_date") == target_iso or target_iso in note:
            return tx
    return None


def verify_meal_purchase(
    page: Page,
    config: AppConfig,
    db: DatabaseManager,
    meal_date: date,
    *,
    check_dashboard: bool = True,
) -> VerificationResult:
    """Verify a meal purchase across Transaction History, Daily Meal Summary, and Dashboard."""
    evidence: list[str] = []
    wallet_after: float | None = None
    pending = False
    matched_tx: dict[str, Any] | None = None
    portal_ref: str | None = None

    # 1. Check /student/dining/transactions (most authoritative record with date & balance).
    txs = sync_portal_history(page, config, db)
    tx = find_matching_meal_transaction(txs, meal_date)
    if tx is not None:
        status_lower = (tx.get("status") or "").lower()
        matched_tx = tx
        wallet_after = tx.get("balance_after")
        portal_ref = tx.get("note") or f"Meal deduction {meal_date.isoformat()}"
        if status_lower in _COMPLETED_STATUSES:
            evidence.append(
                f"Transaction history shows '{tx.get('status')}' deduction ({portal_ref})."
            )
        elif status_lower in _PENDING_STATUSES:
            pending = True
            evidence.append(
                f"Transaction history shows '{tx.get('status')}' deduction ({portal_ref})."
            )
        elif status_lower in _FAILED_STATUSES:
            evidence.append(
                f"Transaction history shows '{tx.get('status')}' for {meal_date.isoformat()}."
            )

    # 2. Check /student/dining Daily Meal Summary & barcode presence.
    navigate_to_dining(page, config)
    dining_snap = read_dining_snapshot(page)
    if wallet_after is None:
        wallet_after = dining_snap.wallet_balance
    summary_row = dining_snap.summary_has_date(meal_date)
    if summary_row is not None:
        evidence.append(
            f"Daily Meal Summary lists {summary_row.get('meal_type', 'meal')} for {meal_date.isoformat()}."
        )
    if dining_snap.barcode_present:
        evidence.append("Token barcode card is visible on Dining Management page.")

    # 3. Check /dashboard Tomorrow's Meal summary.
    if check_dashboard:
        dash = read_dashboard_snapshot(page, config)
        if wallet_after is None:
            wallet_after = dash.wallet_balance
        if dash.indicates_already_purchased:
            evidence.append(f"Dashboard shows Tomorrow's Meal as '{dash.tomorrows_meal_status}'.")

    tx_confirmed = bool(
        matched_tx and (matched_tx.get("status") or "").lower() in _COMPLETED_STATUSES
    )
    tx_failed = bool(
        matched_tx and (matched_tx.get("status") or "").lower() in _FAILED_STATUSES
    )
    verified = (tx_confirmed or summary_row is not None) and not (tx_failed and summary_row is None)

    return VerificationResult(
        verified=verified,
        pending=pending and not verified,
        evidence=evidence,
        wallet_balance_after=wallet_after,
        portal_reference=portal_ref,
        matched_tx=matched_tx,
        summary_row=summary_row,
        barcode_present=dining_snap.barcode_present,
    )
