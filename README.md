# RUET Meal Token Automation

[![Download Android APK](https://img.shields.io/badge/Download_Android_APK-Latest_Release-2ea44f?style=for-the-badge&logo=android&logoColor=white)](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest/download/ruet-meal-token.apk)

> **Android App (Recommended — no laptop or server needed):**
> - **[Direct Download: `ruet-meal-token.apk` (Latest)](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest/download/ruet-meal-token.apk)**
> - **[View All Releases & Notes](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest)**
> - See [`android/README.md`](android/README.md) for phone setup (Notifications, Exact Alarms, Battery → Unrestricted).

A Windows 11 desktop, Ubuntu/Telegram server, and standalone Android application that automates preparing (and optionally purchasing) your daily next-day meal token on `https://students.ruet.ac.bd`.

## Safety & Portal Notes

- **Verified against the live RUET Student Portal DOM:**
  - Login: `/login` (`#email`, `#password`, `#remember_me`, `Sign In to Portal`, Laravel CSRF `_token`, no CAPTCHA/OTP detected).
  - Purchase form: `/student/dining` → `Purchase Next-Day Meal` (`form[action$="/student/dining/token"]`, `select#meal_type` with `lunch`, `dinner`, `both`).
  - Date is **server-locked to tomorrow** (`next_day`) — no date picker exists.
  - Guest Coupon, Recharge, and Transfer forms are **never touched** (selectors are strictly scoped to `/student/dining/token`, avoiding Guest Coupon's overlapping `name="meal_type"` and misconfigured `<label for="meal_type">`).
  - Verification reads `/student/dining/transactions`, `/student/dining` Daily Meal Summary, and `/dashboard` Tomorrow's Meal status.
- **Credentials never live in source code or JSON:** passwords are stored exclusively in **Windows Credential Manager** via `keyring` (`WinVaultKeyring`).
- **Default mode is Semi-Automatic:** logs in, verifies wallet balance & duplicate status, selects the configured meal, stops **before** clicking **Buy**, and sends a Windows desktop notification.
- **Fully Automatic mode is opt-in:** requires switching mode to `Fully Automatic` **and** explicitly checking the confirmation box authorizing automated prepaid Dining Wallet purchases.
- **No security bypass:** if CAPTCHA, reCAPTCHA, hCaptcha, Turnstile, OTP, or MFA ever appears, automation halts immediately and notifies you.
- **Duplicate protection:** cross-checks local SQLite (`purchases` partial unique index), synced portal transaction history (`Meal token purchase for YYYY-MM-DD`), Daily Meal Summary, and Dashboard status. Ambiguous post-submit failures keep the local lock until verified manually.

## Project Structure

```text
meal_token_automation/
├── main.py                     # GUI & CLI entrypoint
├── requirements.txt
├── pytest.ini
├── README.md
├── config/
│   └── settings.py             # Config, verified selectors, keyring & redacting logs
├── automation/
│   ├── browser.py              # Playwright Chrome/Edge lifecycle & session state
│   ├── login.py                # Auth, session expiry & CAPTCHA/OTP detection
│   ├── meal_selector.py        # Dining page inspection, balance/price/duplicate checks
│   ├── verification.py         # Transaction history sync & post-purchase verification
│   └── purchase.py             # Dry-run, semi-auto & opt-in auto orchestrator
├── scheduler/
│   └── task_scheduler.py       # Windows Task Scheduler XML/schtasks integration
├── database/
│   └── db_manager.py           # WAL-mode SQLite persistence & atomic locks
├── notifications/
│   └── notifier.py             # Injection-safe Windows 11 desktop toasts
├── gui/
│   └── dashboard.py            # CustomTkinter desktop control panel
├── logs/                       # Rotating logs & debug screenshots (gitignored)
├── data/                       # SQLite DB & saved browser session state (gitignored)
└── tests/                      # Unit & mock-portal Playwright tests
```

## Setup (Windows 11)

**Quick setup:** Double-click **`setup.bat`** (creates `.venv` and installs `requirements.txt`), then double-click **`Launch Dashboard.bat`**.

**Manual setup:**
1. Open PowerShell inside `meal_token_automation/`:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **Browser:** System **Google Chrome** is used by default (`browser_channel = "chrome"`), so no Playwright browser download is required if Chrome is installed. To use Playwright Chromium instead, run:
   ```powershell
   .\.venv\Scripts\playwright.exe install chromium
   ```
   You can also switch to `msedge` in Settings.

## Secure Credential Setup

**Option A — Desktop Dashboard:**
```powershell
.\.venv\Scripts\python.exe main.py
```
Open **Settings & Credentials**, enter your portal email and password, and click **Save Password**. The password is stored solely in Windows Credential Manager (`RUETMealTokenAutomation`).

**Option B — CLI (password input hidden):**
```powershell
.\.venv\Scripts\python.exe main.py --set-credentials
```

## Recommended First Run (Dry-Run)

Always test with a safe dry-run first (never clicks **Buy**):
```powershell
.\.venv\Scripts\python.exe main.py --dry-run
```
Or click **Dry-Run** in the desktop dashboard. Inspect the screenshot saved under `logs/screenshots/`.

## Running Manually

- **Desktop dashboard:**
  ```powershell
  .\.venv\Scripts\python.exe main.py
  ```
- **Manual CLI run (uses configured mode):**
  ```powershell
  .\.venv\Scripts\python.exe main.py --run-now
  ```
- **Override meal or mode for one run:**
  ```powershell
  .\.venv\Scripts\python.exe main.py --run-now --meal both --mode semi_auto
  ```
- **Check status:**
  ```powershell
  .\.venv\Scripts\python.exe main.py --status
  ```

## Scheduling (Windows Task Scheduler)

The scheduled task runs automatically even when the desktop dashboard is closed (using `.venv\Scripts\pythonw.exe` so no console window flashes).

- **From Dashboard:** Go to **Settings & Credentials** → pick your meal, mode, daily time (`HH:MM`), weekdays, and holiday dates (`YYYY-MM-DD`) → toggle **Enable daily Windows Task Scheduler run** → click **Save Configuration & Sync Schedule**.
- **From CLI:**
  ```powershell
  .\.venv\Scripts\python.exe main.py --register-task
  .\.venv\Scripts\python.exe main.py --enable-task
  .\.venv\Scripts\python.exe main.py --disable-task
  .\.venv\Scripts\python.exe main.py --delete-task
  ```
- Holiday skipping checks the **target meal date** (`tomorrow`) by default so a token is not purchased for a holiday.
- In Semi-Automatic scheduled mode, Task Scheduler prepares the form, sends a Windows notification, and stops before clicking **Buy** (`exit code 2`).

## Advance Purchase Notifications

- Default reminder fires **10 minutes** before the scheduled purchase time via Windows desktop toast (WinRT Toast with automatic `NotifyIcon` balloon fallback) **plus** a compact bottom-right countdown popup with **Cancel Purchase**, **Pause Schedule**, and **Hide** buttons.
- Customize the interval in **Settings & Credentials** (`5`, `10`, `15`, or `30` minutes) and optionally enable a **second 5-minute reminder** (automatically deduplicated if your primary interval is already `5` minutes).
- Every reminder shows: **scheduled purchase time**, **selected meal**, **purchase date**, and **remaining time**.
- Works even when the desktop dashboard is closed: Windows Task Scheduler automatically wakes `reminder_minutes_before` minutes early (including midnight wrap-around, e.g., `00:05` Mon → `23:50` Sun), sends reminders, checks live cancellation/pause flags in SQLite, and executes at the exact scheduled time only if still enabled and not cancelled.
- **Zero duplicate reminders:** enforced via SQLite unique `dedupe_key` index inside the `notifications` table. View all reminder and result notifications under **Purchase History → Notifications**.
- **CLI controls for upcoming runs:**
  ```powershell
  .\.venv\Scripts\python.exe main.py --test-reminder
  .\.venv\Scripts\python.exe main.py --cancel-upcoming
  .\.venv\Scripts\python.exe main.py --resume-upcoming
  .\.venv\Scripts\python.exe main.py --pause-schedule
  .\.venv\Scripts\python.exe main.py --resume-schedule
  ```

## Android / iPhone Edition (Always-On Server + Telegram Bot)

Receive **real native push notifications** on your phone lock screen (with tappable **`🛒 Buy Now`**, **`❌ Cancel Purchase`**, and **`⏸ Pause Schedule`** buttons) even when your Windows PC is powered off. Uses Telegram long-polling—no public domain, webhook, or open firewall ports needed.

### 1. Create a Private Telegram Bot (on Android)
1. Open Telegram → search **`@BotFather`** → send `/newbot` → copy the **Bot Token**.
2. Search **`@userinfobot`** (or similar ID lookup bot) → copy your numeric **Telegram User ID** (this restricts the bot strictly to *your* account).
3. Send `/start` to your new bot once so Telegram allows it to message you.

### 2. Configure Secrets on Your Always-On Linux Server / VPS / Raspberry Pi
```bash
cp deploy/.env.example .env
# Edit .env and fill in PORTAL_USERNAME, PORTAL_PASSWORD, TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_ID
# Set PURCHASE_MODE=auto and AUTO_MODE_CONFIRMED=true ONLY if you authorize unattended wallet purchases.
chmod 600 .env
```

### 3. Deploy (Option A — Docker Compose)
```bash
cd deploy
docker compose up -d --build
docker compose logs -f
```

### 3. Deploy (Option B — `systemd` on Ubuntu / Debian / Raspberry Pi)
**One-command setup:**
```bash
bash deploy/install_ubuntu.sh
```
Or run manually:
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-server.txt
.venv/bin/playwright install --with-deps chromium
.venv/bin/python server_main.py --check-env
.venv/bin/python server_main.py --send-test
.venv/bin/python server_main.py --dry-run
# Then copy deploy/meal-token-bot.service to /etc/systemd/system/ and run:
sudo systemctl enable --now meal-token-bot
```

> **Note:** Wrap `PORTAL_PASSWORD` in single quotes (`'...'`) inside `.env` if it contains special characters such as `(`, `)`, `$`, `#`, `&`, or spaces. Any custom reminder interval from `1` to `1440` minutes is supported via `REMINDER_MINUTES` or `/reminder <min>`.

### 4. Telegram Bot Commands
- `/status` — time (`Asia/Dhaka`), meal, mode, schedule, reminders, next run, and last result
- `/cancel` / `/resume` — cancel or restore tomorrow's upcoming purchase
- `/pause` / `/enable` — pause or resume the daily schedule
- `/meal lunch|dinner|both` — change meal
- `/time HH:MM` — change daily purchase time
- `/reminder 5|10|15|30` — change lead time
- `/second5 on|off` — toggle second 5-minute reminder
- `/dryrun` / `/run` / `/history`

> **Hosting note:** Test `--dry-run` on your server first to confirm `students.ruet.ac.bd` is reachable from the server's IP. Keep Telegram app notifications enabled and unmuted for the bot chat.

## Running Automated Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

## Troubleshooting

- **Login fails / session expired:** Confirm credentials via `main.py --set-credentials` or **Clear Session** in Settings to sign in fresh. If the portal adds CAPTCHA or OTP, complete it manually in the browser.
- **Wrong browser channel error:** Confirm Chrome is installed (`chrome`), or switch to `msedge` or `chromium` (after `playwright install chromium`).
- **Insufficient balance:** Recharge your Dining Wallet on the portal (offline recharge minimum `Tk 500.00`).
- **Duplicate prevented after an uncertain failure:** If network dropped *after* clicking Buy, the local lock stays `reserved` intentionally to prevent double charges. Check `/student/dining/transactions` first before clearing anything.
- **Logs & screenshots:** Check `logs/meal_token_automation.log`, `logs/screenshots/`, and the **Logs & Errors** tab in the dashboard. Sensitive passwords and CSRF tokens are automatically redacted from logs.
