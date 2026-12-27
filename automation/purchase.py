"""Purchase execution engine supporting dry-run, semi-auto, and opt-in fully automatic modes."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from automation.browser import BrowserLaunchError, BrowserSession, save_debug_screenshot
from automation.login import (
    LoginFailedError,
    NetworkConnectionError,
    PortalAuthError,
    SecurityChallengeError,
    SessionExpiredError,
    SiteUnavailableError,
    detect_security_challenge,
    ensure_authenticated,
)
from automation.meal_selector import (
    DateMismatchError,
    InsufficientBalanceError,
    MealSelectionError,
    SelectionPlan,
    TokenUnavailableError,
    prepare_meal_selection,
)
from automation.verification import sync_portal_history, verify_meal_purchase
from config.settings import (
    AppConfig,
    CredentialManager,
    DEFAULT_STORAGE_STATE_PATH,
    MEAL_LABELS,
    PORTAL_SELECTORS,
    compute_target_meal_date,
    should_run_on_date,
)
from database.db_manager import DatabaseManager, DuplicatePurchaseError

logger = logging.getLogger("meal_token_automation.purchase")

_FAILURE_TEXT_RE = re.compile(
    r"(insufficient|not enough|failed|error|unable|closed|expired|already|cutoff|limit|invalid)",
    re.IGNORECASE,
)


class NotifierProtocol(Protocol):
    """Notification callback interface implemented by notifications.notifier."""

    def notify(self, event_type: str, title: str, message: str) -> None: ...


@dataclass
class ExecutionSummary:
    """High-level result returned from a single automation run."""

    execution_id: int
    status: str
    mode: str
    meal_date: str | None
    meal_type: str
    message: str
    price: float | None = None
    wallet_balance_before: float | None = None
    wallet_balance_after: float | None = None
    screenshot_path: str | None = None
    attempts: int = 1


def _notify(
    notifier: NotifierProtocol | None,
    event_type: str,
    title: str,
    message: str,
) -> None:
    if notifier is None:
        return
    try:
        notifier.notify(event_type, title, message)
    except Exception as exc:
        logger.warning("Notification delivery failed (%s): %s", event_type, exc)


def _extract_portal_alerts(page: Page) -> str:
    """Extract visible Bootstrap/inline alerts after form submit."""
    messages: list[str] = []
    try:
        alerts = page.locator('.alert, [role="alert"], .invalid-feedback')
        for idx in range(min(alerts.count(), 6)):
            el = alerts.nth(idx)
            if el.is_visible(timeout=300):
                txt = " ".join((el.inner_text(timeout=500) or "").split())
                if txt and "rule: you may purchase" not in txt.lower() and txt not in messages:
                    messages.append(txt[:240])
    except Exception:
        pass
    return "; ".join(messages)


def _sleep_interruptible(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep up to `seconds`; return True if cancelled early."""
    if stop_event is None:
        time.sleep(seconds)
        return False
    return stop_event.wait(timeout=seconds)


def _hold_for_manual_confirmation(
    page: Page,
    *,
    timeout_seconds: int,
    stop_event: threading.Event | None,
) -> str:
    """Keep visible browser open while user reviews/clicks Buy or closes tab.

    Returns one of: 'submitted', 'closed', 'cancelled', 'timeout'.
    """
    initial_url = page.url
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return "cancelled"
        if page.is_closed():
            return "closed"
        try:
            # If the user submitted the regular form, the page typically reloads/redirects
            # or shows a success alert / barcode / missing form.
            if page.url != initial_url:
                return "submitted"
            alerts = _extract_portal_alerts(page).lower()
            if any(k in alerts for k in ("success", "purchased", "token created", "already")):
                return "submitted"
            if page.locator(PORTAL_SELECTORS["regular_token_form"]).count() == 0:
                return "submitted"
        except PlaywrightError:
            return "closed"
        time.sleep(0.75)
    return "timeout"


def _attempt_once(
    *,
    config: AppConfig,
    db: DatabaseManager,
    credential_manager: CredentialManager,
    notifier: NotifierProtocol | None,
    mode: str,
    target_date: date,
    execution_id: int,
    storage_state_path: Path | None,
    stop_event: threading.Event | None,
    hold_for_manual_approval: bool,
    manual_approval_timeout_seconds: int,
) -> ExecutionSummary:
    meal_date_iso = target_date.isoformat()
    meal_label = MEAL_LABELS.get(config.meal_type, config.meal_type)

    # Pre-browser local duplicate check (fast guard before even opening Chrome).
    if mode != "dry_run" and db.has_active_purchase(meal_date_iso):
        msg = f"Duplicate prevented: local records already show a regular meal token for {meal_date_iso}."
        logger.info(msg)
        _notify(notifier, "duplicate", "Duplicate Purchase Prevented", msg)
        return ExecutionSummary(
            execution_id=execution_id,
            status="skipped_duplicate",
            mode=mode,
            meal_date=meal_date_iso,
            meal_type=config.meal_type,
            message=msg,
        )

    # Hard guard for fully automatic mode: requires explicit user opt-in flag.
    if mode == "auto" and not config.auto_mode_confirmed:
        msg = (
            "Fully automatic purchase is blocked because auto_mode_confirmed is False. "
            "Enable and explicitly confirm automatic mode in Settings, or use Semi-Automatic mode."
        )
        logger.warning(msg)
        _notify(notifier, "payment_failed", "Automatic Mode Not Confirmed", msg)
        return ExecutionSummary(
            execution_id=execution_id,
            status="cancelled",
            mode=mode,
            meal_date=meal_date_iso,
            meal_type=config.meal_type,
            message=msg,
        )

    with BrowserSession(config, storage_state_path=storage_state_path) as session:
        page = session.page
        assert page is not None

        # 1. Authenticate (or reuse valid session state).
        ensure_authenticated(
            page,
            config,
            credential_manager,
            storage_state_path=storage_state_path,
            stop_event=stop_event,
            allow_manual_reauth_wait=(mode == "semi_auto" and not config.headless),
        )

        # 2. Sync portal history so manual purchases made outside the app block duplicates.
        sync_portal_history(page, config, db)
        if db.has_portal_meal_deduction(meal_date_iso):
            msg = (
                f"Duplicate prevented: portal transaction history already shows a completed "
                f"meal token deduction for {meal_date_iso}."
            )
            logger.info(msg)
            _notify(notifier, "duplicate", "Duplicate Purchase Prevented", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="skipped_duplicate",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
            )

        # 3. Navigate to /student/dining, inspect availability/price/balance, select meal.
        plan: SelectionPlan = prepare_meal_selection(
            page,
            config,
            expected_date=target_date,
        )
        if plan.already_purchased:
            db.record_external_purchase(
                meal_date=plan.meal_date.isoformat(),
                meal_type=config.meal_type,
                raw_note=plan.already_purchased_reason,
            )
            msg = f"Duplicate prevented: {plan.already_purchased_reason}"
            _notify(notifier, "duplicate", "Duplicate Purchase Prevented", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="skipped_duplicate",
                mode=mode,
                meal_date=plan.meal_date.isoformat(),
                meal_type=config.meal_type,
                message=msg,
                wallet_balance_before=plan.wallet_balance,
            )

        if stop_event is not None and stop_event.is_set():
            return ExecutionSummary(
                execution_id=execution_id,
                status="cancelled",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message="Automation stopped by user before purchase step.",
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
            )

        # 4a. Dry-run mode: stop after selection and save verification screenshot.
        if mode == "dry_run":
            shot = save_debug_screenshot(page, f"dry_run_{meal_date_iso}")
            wallet_txt = f"Tk {plan.wallet_balance:.2f}" if plan.wallet_balance is not None else "unknown"
            msg = (
                f"Dry-run OK: selected {plan.meal_label} for {meal_date_iso} "
                f"(Tk {plan.price:.2f}; wallet {wallet_txt}). "
                "No purchase was submitted."
            )
            return ExecutionSummary(
                execution_id=execution_id,
                status="dry_run_ok",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
                screenshot_path=shot,
            )

        # 4b. Semi-automatic mode (default): prepare form, stop before clicking Buy, notify user.
        if mode == "semi_auto":
            shot = save_debug_screenshot(page, f"awaiting_confirm_{meal_date_iso}")
            wallet_txt = f"Tk {plan.wallet_balance:.2f}" if plan.wallet_balance is not None else "unknown"
            msg = (
                f"Prepared {meal_label} for {meal_date_iso} (Tk {plan.price:.2f}, wallet {wallet_txt}). "
                "Review the browser window and click 'Buy' to complete the purchase."
            )
            db.record_awaiting_confirmation(
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                price=plan.price,
                execution_id=execution_id,
                raw_note="Awaiting manual user confirmation.",
            )
            _notify(notifier, "awaiting_confirmation", "Meal Token Ready for Approval", msg)

            if hold_for_manual_approval and not config.headless:
                outcome = _hold_for_manual_confirmation(
                    page,
                    timeout_seconds=manual_approval_timeout_seconds,
                    stop_event=stop_event,
                )
                if outcome == "submitted":
                    # Give Laravel redirect a brief moment then verify read-only.
                    page.wait_for_timeout(800)
                    ver = verify_meal_purchase(page, config, db, target_date)
                    if ver.verified:
                        p_id = db.record_external_purchase(
                            meal_date=meal_date_iso,
                            meal_type=config.meal_type,
                            price=plan.price,
                            portal_reference=ver.portal_reference,
                            wallet_balance_after=ver.wallet_balance_after,
                            raw_note="; ".join(ver.evidence),
                        )
                        success_msg = (
                            f"Confirmed purchase of {meal_label} for {meal_date_iso} "
                            f"(Tk {plan.price:.2f})."
                        )
                        logger.info("Manual approval completed and verified (purchase_id=%s).", p_id)
                        _notify(notifier, "success", "Meal Token Purchased", success_msg)
                        return ExecutionSummary(
                            execution_id=execution_id,
                            status="success",
                            mode=mode,
                            meal_date=meal_date_iso,
                            meal_type=config.meal_type,
                            message=success_msg,
                            price=plan.price,
                            wallet_balance_before=plan.wallet_balance,
                            wallet_balance_after=ver.wallet_balance_after,
                            screenshot_path=shot,
                        )
                elif outcome == "cancelled":
                    return ExecutionSummary(
                        execution_id=execution_id,
                        status="cancelled",
                        mode=mode,
                        meal_date=meal_date_iso,
                        meal_type=config.meal_type,
                        message="Stopped while awaiting manual confirmation. No purchase submitted by automation.",
                        price=plan.price,
                        wallet_balance_before=plan.wallet_balance,
                        screenshot_path=shot,
                    )

            return ExecutionSummary(
                execution_id=execution_id,
                status="awaiting_confirmation",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
                screenshot_path=shot,
            )

        # 4c. Fully automatic mode (explicitly confirmed only).
        challenge = detect_security_challenge(page)
        if challenge:
            raise SecurityChallengeError(
                f"{challenge} appeared before purchase submission. Stopping safely."
            )

        # Atomic SQLite reservation prevents concurrent double-submissions.
        try:
            purchase_id = db.reserve_purchase(
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                price=plan.price,
                source="local_auto",
                execution_id=execution_id,
                raw_note=f"Reserved prior to submit ({plan.meal_label}).",
            )
        except DuplicatePurchaseError as exc:
            msg = str(exc)
            _notify(notifier, "duplicate", "Duplicate Purchase Prevented", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="skipped_duplicate",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                wallet_balance_before=plan.wallet_balance,
            )

        submit_btn = page.locator(PORTAL_SELECTORS["regular_token_submit_btn"])
        if submit_btn.count() != 1 or submit_btn.is_disabled():
            db.mark_purchase_failed(
                purchase_id,
                status="failed",
                raw_note="Buy button disappeared or became disabled before click.",
            )
            raise TokenUnavailableError("Regular meal 'Buy' button is no longer available.")

        # NEVER retry after this point without verifying portal state first!
        logger.info(
            "Submitting regular meal token purchase: date=%s, meal=%s, price=Tk %.2f",
            meal_date_iso,
            config.meal_type,
            plan.price,
        )
        post_alert = ""
        submit_error: str | None = None
        try:
            with page.expect_navigation(
                wait_until="domcontentloaded",
                timeout=config.navigation_timeout_ms,
            ):
                submit_btn.click()
            page.wait_for_timeout(500)
            post_alert = _extract_portal_alerts(page)
        except PlaywrightTimeoutError:
            post_alert = _extract_portal_alerts(page)
        except PlaywrightError as exc:
            submit_error = str(exc)

        post_challenge = detect_security_challenge(page)
        if post_challenge:
            shot = save_debug_screenshot(page, f"post_submit_challenge_{meal_date_iso}")
            msg = (
                f"{post_challenge} appeared after submitting purchase. "
                "Reservation kept locked to prevent duplicate charges; verify portal manually."
            )
            _notify(notifier, "payment_failed", "Manual Verification Required", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="payment_failed",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
                screenshot_path=shot,
            )

        # Verify outcome independently via transaction history, summary table, and dashboard.
        try:
            ver = verify_meal_purchase(page, config, db, target_date)
        except Exception as exc:
            shot = save_debug_screenshot(page, f"verify_uncertain_{meal_date_iso}")
            # Keep DB reservation locked so a future retry cannot double-purchase!
            msg = (
                f"Purchase was submitted, but verification failed ({exc}). "
                f"Lock kept for {meal_date_iso} to prevent duplicate purchase; check portal manually."
            )
            logger.error(msg)
            _notify(notifier, "payment_failed", "Purchase Verification Uncertain", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="payment_failed",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
                screenshot_path=shot,
            )

        if ver.verified:
            db.mark_purchase_completed(
                purchase_id,
                portal_reference=ver.portal_reference,
                wallet_balance_after=ver.wallet_balance_after,
                raw_note="; ".join(ver.evidence),
                price=plan.price,
            )
            shot = save_debug_screenshot(page, f"purchased_{meal_date_iso}")
            bal_txt = (
                f" Remaining balance: Tk {ver.wallet_balance_after:.2f}."
                if ver.wallet_balance_after is not None
                else ""
            )
            msg = f"Verified purchase of {meal_label} for {meal_date_iso} (Tk {plan.price:.2f}).{bal_txt}"
            logger.info(msg)
            _notify(notifier, "success", "Meal Token Purchased", msg)
            return ExecutionSummary(
                execution_id=execution_id,
                status="success",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                price=plan.price,
                wallet_balance_before=plan.wallet_balance,
                wallet_balance_after=ver.wallet_balance_after,
                screenshot_path=shot,
            )

        # Release lock ONLY if portal explicitly indicated failure and not pending/uncertain.
        shot = save_debug_screenshot(page, f"purchase_not_verified_{meal_date_iso}")
        explicit_failure = bool(
            (post_alert and _FAILURE_TEXT_RE.search(post_alert))
            or (ver.matched_tx and (ver.matched_tx.get("status") or "").lower() in ("failed", "rejected", "cancelled"))
        )
        if explicit_failure and not ver.pending and not submit_error:
            db.mark_purchase_failed(
                purchase_id,
                status="failed",
                raw_note=post_alert or "Portal rejected meal purchase.",
            )
            msg = f"Purchase was not completed: {post_alert or 'No token record created on portal.'}"
        else:
            msg = (
                f"Purchase outcome could not be confirmed for {meal_date_iso} "
                f"(pending={ver.pending}, alert={post_alert or 'none'}, error={submit_error or 'none'}). "
                "Local lock kept to prevent duplicate charges; verify portal history manually."
            )

        logger.error(msg)
        _notify(notifier, "payment_failed", "Meal Token Purchase Failed", msg)
        return ExecutionSummary(
            execution_id=execution_id,
            status="payment_failed",
            mode=mode,
            meal_date=meal_date_iso,
            meal_type=config.meal_type,
            message=msg,
            price=plan.price,
            wallet_balance_before=plan.wallet_balance,
            wallet_balance_after=ver.wallet_balance_after,
            screenshot_path=shot,
        )


def run_automation(
    config: AppConfig,
    db: DatabaseManager,
    credential_manager: CredentialManager,
    *,
    notifier: NotifierProtocol | None = None,
    mode_override: str | None = None,
    trigger_source: str = "manual",
    target_date_override: date | None = None,
    storage_state_path: Path | None = DEFAULT_STORAGE_STATE_PATH,
    stop_event: threading.Event | None = None,
    hold_for_manual_approval: bool = True,
    manual_approval_timeout_seconds: int = 300,
) -> ExecutionSummary:
    """Run the full meal-token workflow with logging, SQLite tracking, and bounded safe retries."""
    config.validate()
    mode = mode_override or config.purchase_mode
    if mode not in ("dry_run", "semi_auto", "auto"):
        raise ValueError(f"Unsupported mode: {mode}")

    target_date = target_date_override or compute_target_meal_date()
    meal_date_iso = target_date.isoformat()

    execution_id = db.start_execution(
        trigger_source=trigger_source,
        mode=mode,
        meal_date=meal_date_iso,
        meal_type=config.meal_type,
    )

    # Enforce weekday/holiday rules for scheduled runs (manual/dry-run can always be tested).
    if trigger_source == "scheduled":
        eligible, reason = should_run_on_date(config)
        if not eligible:
            status = "skipped_holiday" if "holiday" in reason.lower() else "skipped_schedule"
            logger.info("Scheduled run skipped: %s", reason)
            db.finish_execution(execution_id, status=status, message=reason)
            db.log_event("INFO", "purchase", status, reason)
            return ExecutionSummary(
                execution_id=execution_id,
                status=status,
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=reason,
            )

    max_attempts = 1 + (config.max_retries if config.retry_on_failure else 0)
    last_summary: ExecutionSummary | None = None

    for attempt in range(1, max_attempts + 1):
        if stop_event is not None and stop_event.is_set():
            summary = ExecutionSummary(
                execution_id=execution_id,
                status="cancelled",
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message="Automation cancelled by user.",
                attempts=attempt,
            )
            db.finish_execution(execution_id, status=summary.status, message=summary.message, attempt_count=attempt)
            return summary

        try:
            summary = _attempt_once(
                config=config,
                db=db,
                credential_manager=credential_manager,
                notifier=notifier,
                mode=mode,
                target_date=target_date,
                execution_id=execution_id,
                storage_state_path=storage_state_path,
                stop_event=stop_event,
                hold_for_manual_approval=hold_for_manual_approval,
                manual_approval_timeout_seconds=manual_approval_timeout_seconds,
            )
            summary.attempts = attempt
            db.finish_execution(
                execution_id,
                status=summary.status,
                message=summary.message,
                price=summary.price,
                wallet_balance_before=summary.wallet_balance_before,
                wallet_balance_after=summary.wallet_balance_after,
                attempt_count=attempt,
                screenshot_path=summary.screenshot_path,
                meal_date=summary.meal_date,
                meal_type=summary.meal_type,
            )
            level = "WARNING" if summary.status in ("payment_failed", "cancelled") else "INFO"
            db.log_event(level, "purchase", summary.status, summary.message)
            return summary

        except (NetworkConnectionError, SiteUnavailableError, BrowserLaunchError) as exc:
            status = "site_error"
            msg = str(exc)
            logger.warning("Transient failure on attempt %d/%d: %s", attempt, max_attempts, msg)
            db.log_event("WARNING", "purchase", status, f"Attempt {attempt}/{max_attempts}: {msg}")
            last_summary = ExecutionSummary(
                execution_id=execution_id,
                status=status,
                mode=mode,
                meal_date=meal_date_iso,
                meal_type=config.meal_type,
                message=msg,
                attempts=attempt,
            )
            if attempt < max_attempts:
                if _sleep_interruptible(config.retry_delay_seconds, stop_event):
                    last_summary.status = "cancelled"
                    last_summary.message = "Cancelled during retry wait."
                    break
                continue
            _notify(notifier, "website_unavailable", "Website Unavailable", msg)

        except InsufficientBalanceError as exc:
            last_summary = _record_terminal_error(db, notifier, execution_id, mode, meal_date_iso, config.meal_type, "insufficient_balance", "insufficient_balance", "Insufficient Wallet Balance", str(exc), attempt)
            break
        except TokenUnavailableError as exc:
            last_summary = _record_terminal_error(db, notifier, execution_id, mode, meal_date_iso, config.meal_type, "unavailable", "unavailable", "Meal Token Unavailable", str(exc), attempt)
            break
        except (LoginFailedError, SessionExpiredError, SecurityChallengeError) as exc:
            err_status = "session_expired" if isinstance(exc, SessionExpiredError) else "login_failed"
            title = (
                "Security Challenge Detected"
                if isinstance(exc, SecurityChallengeError)
                else "Portal Login Required"
            )
            last_summary = _record_terminal_error(db, notifier, execution_id, mode, meal_date_iso, config.meal_type, err_status, "login_failed", title, str(exc), attempt)
            break
        except (DateMismatchError, MealSelectionError, PortalAuthError) as exc:
            last_summary = _record_terminal_error(db, notifier, execution_id, mode, meal_date_iso, config.meal_type, "error", "website_unavailable", "Meal Automation Error", str(exc), attempt)
            break
        except Exception as exc:
            logger.exception("Unexpected error during meal token automation")
            last_summary = _record_terminal_error(db, notifier, execution_id, mode, meal_date_iso, config.meal_type, "error", "website_unavailable", "Unexpected Automation Error", str(exc), attempt)
            break

    assert last_summary is not None
    db.finish_execution(
        execution_id,
        status=last_summary.status,
        message=last_summary.message,
        attempt_count=last_summary.attempts,
        error_details=last_summary.message,
    )
    return last_summary


def _record_terminal_error(
    db: DatabaseManager,
    notifier: NotifierProtocol | None,
    execution_id: int,
    mode: str,
    meal_date_iso: str,
    meal_type: str,
    status: str,
    notify_event: str,
    notify_title: str,
    message: str,
    attempts: int,
) -> ExecutionSummary:
    logger.error("%s: %s", status, message)
    db.log_event("ERROR", "purchase", status, message)
    _notify(notifier, notify_event, notify_title, message)
    return ExecutionSummary(
        execution_id=execution_id,
        status=status,
        mode=mode,
        meal_date=meal_date_iso,
        meal_type=meal_type,
        message=message,
        attempts=attempts,
    )
