"""Playwright browser lifecycle, isolated session state, and debug screenshot helpers."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    sync_playwright,
)

from config.settings import AppConfig, DEFAULT_STORAGE_STATE_PATH, SCREENSHOTS_DIR

logger = logging.getLogger("meal_token_automation.browser")

MAX_SCREENSHOTS = 30
_SAFE_LABEL_RE = re.compile(r"[^a-zA-Z0-9_-]+")


class BrowserLaunchError(RuntimeError):
    """Raised when Playwright cannot launch the configured browser."""


def save_debug_screenshot(
    page: Page | None,
    label: str,
    screenshots_dir: Path = SCREENSHOTS_DIR,
    max_keep: int = MAX_SCREENSHOTS,
) -> str | None:
    """Capture a viewport screenshot for debugging; never raises on failure."""
    if page is None:
        return None
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        safe_label = _SAFE_LABEL_RE.sub("_", label).strip("_") or "debug"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = screenshots_dir / f"{stamp}_{safe_label}.png"
        page.screenshot(path=str(target), full_page=False, timeout=10000)
        _prune_old_screenshots(screenshots_dir, max_keep)
        logger.info("Saved debug screenshot: %s", target.name)
        return str(target)
    except Exception as exc:
        logger.warning("Could not save debug screenshot (%s): %s", label, exc)
        return None


def _prune_old_screenshots(screenshots_dir: Path, max_keep: int) -> None:
    """Keep only the most recent `max_keep` PNG screenshots."""
    if max_keep <= 0:
        return
    pngs = sorted(
        screenshots_dir.glob("*.png"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in pngs[max_keep:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass


def _load_valid_storage_state(path: Path | None) -> str | None:
    """Return string path if `path` exists and holds valid JSON, else None."""
    if path is None or not path.exists():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(parsed, dict) and "cookies" in parsed:
            return str(path)
        logger.warning("Ignoring invalid browser state file (missing cookies key): %s", path)
        return None
    except Exception as exc:
        logger.warning("Ignoring corrupt browser state file %s: %s", path, exc)
        return None


def save_storage_state(context: BrowserContext, path: Path | None) -> bool:
    """Persist Playwright cookies/localStorage state to a local gitignored file."""
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(".tmp")
        context.storage_state(path=str(tmp_path))
        tmp_path.replace(path)
        logger.info("Saved authenticated browser session state.")
        return True
    except Exception as exc:
        logger.warning("Failed to persist browser session state: %s", exc)
        return False


def clear_storage_state(path: Path | None) -> None:
    """Remove saved browser session state file if present."""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not delete browser state file %s: %s", path, exc)


class BrowserSession:
    """Managed Playwright browser context isolated from the user's personal Chrome profile."""

    def __init__(
        self,
        config: AppConfig,
        *,
        headless: bool | None = None,
        storage_state_path: Path | None = DEFAULT_STORAGE_STATE_PATH,
    ) -> None:
        self.config = config
        self.headless = config.headless if headless is None else headless
        self.storage_state_path = storage_state_path
        self._playwright: Playwright | None = None
        self.browser: Browser | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None

    def start(self) -> Page:
        """Start Playwright, launch configured browser, and open a configured page."""
        try:
            self._playwright = sync_playwright().start()
            launch_kwargs: dict[str, Any] = {
                "headless": self.headless,
                "args": ["--disable-dev-shm-usage"],
            }
            if self.config.browser_channel in ("chrome", "msedge"):
                launch_kwargs["channel"] = self.config.browser_channel

            self.browser = self._playwright.chromium.launch(**launch_kwargs)
            context_kwargs: dict[str, Any] = {
                "viewport": {"width": 1366, "height": 860},
                "ignore_https_errors": False,
            }
            valid_state = _load_valid_storage_state(self.storage_state_path)
            if valid_state:
                context_kwargs["storage_state"] = valid_state
                logger.info("Loaded saved browser session state.")

            self.context = self.browser.new_context(**context_kwargs)
            self.context.set_default_navigation_timeout(self.config.navigation_timeout_ms)
            self.context.set_default_timeout(self.config.action_timeout_ms)
            self.page = self.context.new_page()
            return self.page
        except PlaywrightError as exc:
            self.close()
            hint = ""
            if self.config.browser_channel == "chrome":
                hint = " Ensure Google Chrome is installed, or switch browser to 'chromium' or 'msedge'."
            elif self.config.browser_channel == "msedge":
                hint = " Ensure Microsoft Edge is installed, or switch browser to 'chrome' or 'chromium'."
            else:
                hint = " Run 'playwright install chromium' inside the virtual environment."
            raise BrowserLaunchError(f"Failed to launch {self.config.browser_channel}: {exc}.{hint}") from exc
        except Exception as exc:
            self.close()
            raise BrowserLaunchError(f"Unexpected browser startup error: {exc}") from exc

    def save_state(self) -> bool:
        """Persist current context cookies/session state."""
        if self.context is None:
            return False
        return save_storage_state(self.context, self.storage_state_path)

    def is_alive(self) -> bool:
        """Return True if browser and page appear usable."""
        try:
            return (
                self.browser is not None
                and self.browser.is_connected()
                and self.page is not None
                and not self.page.is_closed()
            )
        except Exception:
            return False

    def close(self) -> None:
        """Close page, context, browser, and Playwright safely."""
        for obj, method in (
            (self.page, "close"),
            (self.context, "close"),
            (self.browser, "close"),
            (self._playwright, "stop"),
        ):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self.page = None
        self.context = None
        self.browser = None
        self._playwright = None

    def __enter__(self) -> BrowserSession:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
