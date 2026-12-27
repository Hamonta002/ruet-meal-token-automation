"""Authentication, session verification, and security-challenge detection."""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import (
    Error as PlaywrightError,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
)

from automation.browser import save_storage_state
from config.settings import (
    AppConfig,
    CredentialManager,
    DEFAULT_STORAGE_STATE_PATH,
    PORTAL_PATHS,
    PORTAL_SELECTORS,
)

logger = logging.getLogger("meal_token_automation.login")

_SECURITY_CHALLENGE_SELECTORS: tuple[tuple[str, str, bool], ...] = (
    # (selector, label, require_visible)
    ('iframe[src*="recaptcha"], .g-recaptcha, [data-sitekey]', "CAPTCHA (reCAPTCHA)", False),
    ('iframe[src*="hcaptcha"], .h-captcha', "CAPTCHA (hCaptcha)", False),
    ('iframe[src*="challenges.cloudflare"], .cf-turnstile', "CAPTCHA (Cloudflare Turnstile)", False),
    ('input:not([type="hidden"])[name*="captcha" i], input:not([type="hidden"])[id*="captcha" i]', "CAPTCHA input", True),
    ('input:not([type="hidden"])[name*="otp" i], input:not([type="hidden"])[id*="otp" i], input[autocomplete="one-time-code"]', "OTP / MFA verification", True),
)

_OTP_TEXT_RE = re.compile(
    r"\b(one[- ]time password|enter (?:the )?(?:otp|verification code)|two[- ]factor|2fa|mfa)\b",
    re.IGNORECASE,
)
_CAPTCHA_TEXT_RE = re.compile(
    r"\b(verify you are human|complete the captcha|i am not a robot)\b",
    re.IGNORECASE,
)
_NETWORK_ERR_MARKERS: tuple[str, ...] = (
    "err_name_not_resolved",
    "err_internet_disconnected",
    "err_connection_refused",
    "err_connection_reset",
    "err_connection_timed_out",
    "err_network_changed",
)


class PortalAuthError(RuntimeError):
    """Base exception for portal authentication and navigation errors."""


class NetworkConnectionError(PortalAuthError):
    """Raised on transient DNS, TCP, or internet connectivity failures."""


class SiteUnavailableError(PortalAuthError):
    """Raised when the portal responds with HTTP 5xx or is unreachable."""


class SecurityChallengeError(PortalAuthError):
    """Raised when CAPTCHA, OTP, MFA, or anti-bot gates are detected (never bypassed)."""


class SessionExpiredError(PortalAuthError):
    """Raised when the session expired and manual reauthentication is required."""


class LoginFailedError(PortalAuthError):
    """Raised when login fails due to invalid credentials or missing config."""


@dataclass
class LoginResult:
    """Outcome summary of authentication check/login."""

    authenticated: bool
    used_saved_session: bool
    had_expired_session: bool
    message: str


def _safe_body_text(page: Page) -> str:
    try:
        return page.locator("body").inner_text(timeout=3000) or ""
    except Exception:
        return ""


def _safe_url_path(page: Page) -> str:
    try:
        return urlparse(page.url).path.rstrip("/").lower()
    except Exception:
        return ""


def detect_security_challenge(page: Page) -> str | None:
    """Detect CAPTCHA, OTP, MFA, or anti-bot challenges without trying to bypass them."""
    for selector, label, require_visible in _SECURITY_CHALLENGE_SELECTORS:
        try:
            locator = page.locator(selector)
            if locator.count() > 0:
                if not require_visible or locator.first.is_visible(timeout=500):
                    return label
        except Exception:
            continue

    body_text = _safe_body_text(page)
    if _CAPTCHA_TEXT_RE.search(body_text):
        return "CAPTCHA / human verification"
    if _OTP_TEXT_RE.search(body_text):
        return "OTP / MFA verification"
    return None


def is_login_page(page: Page) -> bool:
    """Return True if the page is showing the login route or login form."""
    path = _safe_url_path(page)
    if path == PORTAL_PATHS["login"]:
        return True
    try:
        email_visible = page.locator(PORTAL_SELECTORS["login_email"]).count() > 0
        pwd_visible = page.locator(PORTAL_SELECTORS["login_password"]).count() > 0
        return email_visible and pwd_visible
    except Exception:
        return False


def is_authenticated_page(page: Page) -> bool:
    """Return True if the page displays authenticated RUET portal navigation."""
    if is_login_page(page):
        return False
    try:
        has_sidebar = page.locator(PORTAL_SELECTORS["sidebar_menu"]).count() > 0
        has_logout = page.locator(PORTAL_SELECTORS["logout_form"]).count() > 0
        return has_sidebar or has_logout
    except Exception:
        return False


def _extract_login_error(page: Page) -> str:
    """Read visible login validation/error alerts safely without echoing sensitive values."""
    messages: list[str] = []
    try:
        alerts = page.locator(PORTAL_SELECTORS["login_error_alerts"])
        count = min(alerts.count(), 5)
        for idx in range(count):
            el = alerts.nth(idx)
            if el.is_visible(timeout=300):
                txt = " ".join((el.inner_text(timeout=500) or "").split())
                if txt and txt not in messages:
                    messages.append(txt[:200])
    except Exception:
        pass
    return "; ".join(messages) if messages else "Still on login page after submitting credentials."


def navigate_checked(page: Page, url: str, timeout_ms: int) -> Response | None:
    """Navigate to `url` with network and HTTP 5xx classification."""
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError as exc:
        raise NetworkConnectionError(f"Timed out loading {url} after {timeout_ms} ms.") from exc
    except PlaywrightError as exc:
        err_lower = str(exc).lower()
        if any(marker in err_lower for marker in _NETWORK_ERR_MARKERS):
            raise NetworkConnectionError(f"Network error reaching {url}: {exc}") from exc
        raise SiteUnavailableError(f"Browser navigation failed for {url}: {exc}") from exc

    if response is not None and response.status >= 500:
        raise SiteUnavailableError(
            f"Portal returned HTTP {response.status} at {url}. Try again later."
        )
    return response


def wait_for_manual_login(
    page: Page,
    timeout_seconds: int = 180,
    stop_event: threading.Event | None = None,
) -> bool:
    """Wait in a visible browser for the user to finish signing in manually."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if is_authenticated_page(page):
            return True
        time.sleep(0.5)
    return False


def ensure_authenticated(
    page: Page,
    config: AppConfig,
    credential_manager: CredentialManager,
    *,
    storage_state_path: Path | None = DEFAULT_STORAGE_STATE_PATH,
    stop_event: threading.Event | None = None,
    allow_manual_reauth_wait: bool = False,
) -> LoginResult:
    """Verify session on dashboard; authenticate via Credential Manager if redirected to login."""
    if stop_event is not None and stop_event.is_set():
        raise PortalAuthError("Cancelled before authentication.")

    dashboard_url = config.portal_url("dashboard")
    logger.info("Opening portal dashboard: %s", dashboard_url)
    navigate_checked(page, dashboard_url, config.navigation_timeout_ms)

    challenge = detect_security_challenge(page)
    if challenge:
        raise SecurityChallengeError(
            f"{challenge} detected on portal. Manual action is required; automation will not bypass it."
        )

    if is_authenticated_page(page):
        logger.info("Reused valid authenticated session.")
        save_storage_state(page.context, storage_state_path)
        return LoginResult(
            authenticated=True,
            used_saved_session=True,
            had_expired_session=False,
            message="Authenticated using existing session.",
        )

    if not is_login_page(page):
        raise SiteUnavailableError(
            f"Unexpected page state at {page.url}; neither dashboard nor login form was found."
        )

    logger.info("Session not active or expired; login page detected.")
    had_expired_session = bool(storage_state_path and storage_state_path.exists())

    username = config.username.strip()
    password = credential_manager.get_password(username) if username else None

    if config.require_manual_login_on_expiry or not username or not password:
        if allow_manual_reauth_wait and not config.headless:
            logger.info("Waiting for user to reauthenticate manually in the browser window.")
            if wait_for_manual_login(page, stop_event=stop_event):
                save_storage_state(page.context, storage_state_path)
                return LoginResult(
                    authenticated=True,
                    used_saved_session=False,
                    had_expired_session=had_expired_session,
                    message="Authenticated manually by user.",
                )
        reason = (
            "Manual login required on session expiry."
            if config.require_manual_login_on_expiry
            else "No saved credentials found in Windows Credential Manager for the configured account."
        )
        raise SessionExpiredError(
            f"Session expired or not signed in. {reason} Please configure credentials or sign in manually."
        )

    # Verify verified login form elements exist (detect unexpected layout changes cleanly).
    email_input = page.locator(PORTAL_SELECTORS["login_email"])
    password_input = page.locator(PORTAL_SELECTORS["login_password"])
    submit_btn = page.locator(PORTAL_SELECTORS["login_submit"])
    if email_input.count() == 0 or password_input.count() == 0 or submit_btn.count() == 0:
        raise SiteUnavailableError(
            "Login page layout changed: expected email, password, or submit button was not found."
        )

    logger.info("Submitting credentials from Windows Credential Manager.")
    email_input.fill(username)
    password_input.fill(password)

    remember_box = page.locator(PORTAL_SELECTORS["login_remember"])
    if remember_box.count() > 0:
        try:
            remember_box.check()
        except Exception:
            pass

    if stop_event is not None and stop_event.is_set():
        raise PortalAuthError("Cancelled before submitting login form.")

    try:
        with page.expect_navigation(
            wait_until="domcontentloaded",
            timeout=config.navigation_timeout_ms,
        ):
            submit_btn.click()
    except PlaywrightTimeoutError:
        # Some responses validate client-side or stay on page with an alert.
        pass
    except PlaywrightError as exc:
        err_lower = str(exc).lower()
        if any(marker in err_lower for marker in _NETWORK_ERR_MARKERS):
            raise NetworkConnectionError(f"Network error during login submission: {exc}") from exc
        raise LoginFailedError(f"Login submission failed: {exc}") from exc

    # Wait briefly for any post-login redirect or alert render.
    page.wait_for_timeout(500)

    post_challenge = detect_security_challenge(page)
    if post_challenge:
        raise SecurityChallengeError(
            f"{post_challenge} appeared after login. Please complete it manually; automation will not bypass it."
        )

    if is_authenticated_page(page):
        save_storage_state(page.context, storage_state_path)
        logger.info("Login succeeded and session state saved.")
        return LoginResult(
            authenticated=True,
            used_saved_session=False,
            had_expired_session=had_expired_session,
            message="Logged in successfully.",
        )

    if is_login_page(page):
        detail = _extract_login_error(page)
        raise LoginFailedError(f"Login failed: {detail}")

    raise SiteUnavailableError(
        f"Unexpected redirect after login to {page.url}; dashboard markers not found."
    )
