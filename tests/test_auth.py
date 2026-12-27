"""Tests for BrowserSession, login flow, session reuse, expiry, and CAPTCHA refusal."""

from __future__ import annotations

import threading
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator
from urllib.parse import parse_qs

import pytest

from automation.browser import BrowserSession, save_debug_screenshot
from automation.login import (
    LoginFailedError,
    SecurityChallengeError,
    SessionExpiredError,
    ensure_authenticated,
)
from config.settings import AppConfig, CredentialManager


class FakeKeyring:
    def __init__(self, initial: dict[tuple[str, str], str] | None = None) -> None:
        self.store = dict(initial or {})

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


LOGIN_HTML = """<!doctype html>
<html><head><title>RUET STUDENT PORTAL</title></head>
<body>
  <h4>Sign In</h4>
  {error_block}
  {captcha_block}
  <form method="POST" action="/login">
    <input type="hidden" name="_token" value="dummy-csrf-token" autocomplete="off">
    <label for="email">EMAIL ADDRESS</label>
    <input type="email" id="email" name="email" autocomplete="username" required>
    <label for="password">PASSWORD</label>
    <input type="password" id="password" name="password" autocomplete="current-password" required>
    <input type="checkbox" id="remember_me" name="remember">
    <button type="submit">Sign In to Portal</button>
  </form>
</body></html>
"""

DASHBOARD_HTML = """<!doctype html>
<html><head><title>RUET STUDENT PORTAL</title></head>
<body>
  <aside id="layout-menu">
    <a class="menu-link" href="/student/dining">Dining Management</a>
  </aside>
  <form method="POST" action="/logout"><button type="submit">Logout</button></form>
</body></html>
"""


class MockPortalState:
    def __init__(self) -> None:
        self.valid_email = "student@ruet.ac.bd"
        self.valid_password = "correct-password"
        self.show_captcha = False
        self.active_sessions: set[str] = set()
        self.login_attempts = 0


def _make_handler(state: MockPortalState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _session_valid(self) -> bool:
            raw = self.headers.get("Cookie", "")
            cookie = SimpleCookie()
            cookie.load(raw)
            morsel = cookie.get("ruet_session")
            return bool(morsel and morsel.value in state.active_sessions)

        def _send_html(self, body: str, status: int = 200, set_cookie: str | None = None) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            if set_cookie:
                self.send_header("Set-Cookie", set_cookie)
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/dashboard":
                if self._session_valid():
                    self._send_html(DASHBOARD_HTML)
                else:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
            elif self.path.startswith("/login"):
                error_block = (
                    '<div class="alert alert-danger">These credentials do not match our records.</div>'
                    if "err=1" in self.path
                    else ""
                )
                captcha_block = (
                    '<div class="g-recaptcha" data-sitekey="mock-key"></div>'
                    if state.show_captcha
                    else ""
                )
                self._send_html(
                    LOGIN_HTML.format(error_block=error_block, captcha_block=captcha_block)
                )
            else:
                self._send_html("Not found", status=404)

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/login":
                state.login_attempts += 1
                length = int(self.headers.get("Content-Length", "0"))
                data = parse_qs(self.rfile.read(length).decode("utf-8"))
                email = (data.get("email") or [""])[0]
                password = (data.get("password") or [""])[0]
                if email == state.valid_email and password == state.valid_password:
                    sid = "valid-session-123"
                    state.active_sessions.add(sid)
                    self.send_response(302)
                    self.send_header("Set-Cookie", f"ruet_session={sid}; Path=/; HttpOnly")
                    self.send_header("Location", "/dashboard")
                    self.end_headers()
                else:
                    self.send_response(302)
                    self.send_header("Location", "/login?err=1")
                    self.end_headers()
            else:
                self._send_html("Not found", status=404)

    return Handler


@pytest.fixture()
def mock_portal() -> Iterator[tuple[str, MockPortalState]]:
    state = MockPortalState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    host, port = server.server_address
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}", state
    finally:
        server.shutdown()
        server.server_close()


def _test_config(base_url: str, username: str = "student@ruet.ac.bd") -> AppConfig:
    # Skip AppConfig.validate() HTTPS enforcement solely for localhost mock server tests.
    return AppConfig(
        base_url=base_url,
        username=username,
        browser_channel="chrome",
        headless=True,
    )


def test_login_and_session_reuse_with_saved_state(
    mock_portal: tuple[str, MockPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_portal
    state_file = tmp_path / "browser_state.json"
    creds = CredentialManager(backend=FakeKeyring())
    creds.save_password("student@ruet.ac.bd", "correct-password")
    cfg = _test_config(base_url)

    # First run performs login and writes storage state.
    with BrowserSession(cfg, headless=True, storage_state_path=state_file) as session:
        res1 = ensure_authenticated(
            session.page, cfg, creds, storage_state_path=state_file
        )
        assert res1.authenticated is True
        assert res1.used_saved_session is False
        assert state_file.exists()
        assert state.login_attempts == 1
        shot = save_debug_screenshot(session.page, "auth ok", tmp_path / "shots")
        assert shot is not None and Path(shot).exists()

    # Second run reuses saved cookie without re-submitting login form.
    with BrowserSession(cfg, headless=True, storage_state_path=state_file) as session:
        res2 = ensure_authenticated(
            session.page, cfg, creds, storage_state_path=state_file
        )
        assert res2.authenticated is True
        assert res2.used_saved_session is True
        assert state.login_attempts == 1

    # Expiring the server session forces re-login cleanly.
    state.active_sessions.clear()
    with BrowserSession(cfg, headless=True, storage_state_path=state_file) as session:
        res3 = ensure_authenticated(
            session.page, cfg, creds, storage_state_path=state_file
        )
        assert res3.authenticated is True
        assert res3.had_expired_session is True
        assert state.login_attempts == 2


def test_invalid_password_raises_clear_error(
    mock_portal: tuple[str, MockPortalState],
    tmp_path: Path,
) -> None:
    base_url, _ = mock_portal
    creds = CredentialManager(backend=FakeKeyring())
    creds.save_password("student@ruet.ac.bd", "wrong-password")
    cfg = _test_config(base_url)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        with pytest.raises(LoginFailedError, match="do not match our records"):
            ensure_authenticated(
                session.page, cfg, creds, storage_state_path=tmp_path / "s.json"
            )


def test_missing_credentials_raises_session_expired(
    mock_portal: tuple[str, MockPortalState],
    tmp_path: Path,
) -> None:
    base_url, _ = mock_portal
    creds = CredentialManager(backend=FakeKeyring())
    cfg = _test_config(base_url)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        with pytest.raises(SessionExpiredError, match="No saved credentials"):
            ensure_authenticated(
                session.page, cfg, creds, storage_state_path=tmp_path / "s.json"
            )


def test_captcha_is_never_bypassed(
    mock_portal: tuple[str, MockPortalState],
    tmp_path: Path,
) -> None:
    base_url, state = mock_portal
    state.show_captcha = True
    creds = CredentialManager(backend=FakeKeyring())
    creds.save_password("student@ruet.ac.bd", "correct-password")
    cfg = _test_config(base_url)

    with BrowserSession(cfg, headless=True, storage_state_path=tmp_path / "s.json") as session:
        with pytest.raises(SecurityChallengeError, match="reCAPTCHA"):
            ensure_authenticated(
                session.page, cfg, creds, storage_state_path=tmp_path / "s.json"
            )
        assert state.login_attempts == 0
