# RUET Meal Token — Standalone Android App

[![Download Android APK](https://img.shields.io/badge/Download_Android_APK-Latest_Release-2ea44f?style=for-the-badge&logo=android&logoColor=white)](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest/download/ruet-meal-token.apk)

**Direct Download:** [`ruet-meal-token.apk` (Latest Release)](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest/download/ruet-meal-token.apk) · [All Releases](https://github.com/Hamonta002/ruet-meal-token-automation/releases/latest)

A native Android app (`.apk`) that automates your daily next-day RUET Student Portal meal token **100% on your phone**—no laptop, no VPS, no credit card, and no Telegram required.

## Features
- **Lightweight native HTTP engine** (`OkHttp` + `Jsoup`): no heavy Chromium browser (~2 MB RAM, uses your phone's Bangladesh Wi-Fi/mobile data IP).
- **Real background scheduling:** `AlarmManager` (`setExactAndAllowWhileIdle`) + `WorkManager` + `BOOT_COMPLETED` receiver (survives app close & phone restart).
- **Interactive lock-screen notifications** with **`Buy Now`**, **`Cancel`**, and **`Pause`** buttons.
- **Custom reminders:** any lead time **`1–1440` minutes** + optional **5-minute follow-up reminder**.
- **Hardware-encrypted credentials:** portal password and session cookies stored with **Android Keystore AES-256-GCM**.
- **All safety guards preserved:**
  - **Semi-Automatic** by default + explicit opt-in checkbox for **Fully Automatic**.
  - Strictly posts to `/student/dining/token` (never touches Guest Coupon, Recharge, or Transfer).
  - Duplicate prevention via local SQLite + live `/student/dining/transactions` + Daily Meal Summary + Dashboard checks.
  - Immediately halts and notifies if CAPTCHA/OTP/MFA ever appears (never bypasses).

## Build Your Installable `.apk` in ~3 Minutes via GitHub Actions (No Local Install Needed)

1. Create a **new empty** (private or public) repository on [github.com/new](https://github.com/new), e.g., `ruet-meal-token-android`.
2. Push **this folder** (`ruet_meal_token_android/`):
   ```powershell
   cd "d:\Projects\automate token\ruet_meal_token_android"
   git add .
   git commit -m "Initial commit: standalone Android meal token app"
   git remote add origin https://github.com/YOUR_USERNAME/ruet-meal-token-android.git
   git push -u origin main
   ```
3. On GitHub, open the **Actions** tab → click the **`Build Android APK`** workflow run.
   - It automatically runs all unit tests (`MockWebServer` tests against the real RUET DOM) and builds `app-debug.apk`.
4. When it turns green, scroll down to **Artifacts** → download **`ruet-meal-token-apk`** → unzip to get **`app-debug.apk`**.
5. Send `app-debug.apk` to your Android phone, tap it, allow *"Install unknown apps"* for your browser/Files app, and install.

## First-Time Phone Setup Checklist
1. Open **RUET Meal Token** and allow **Notifications** when prompted.
2. On **Overview**, if you see **Exact Alarm Permission Needed**, tap it and allow **Alarms & reminders**.
3. Tap **Battery Setup** → **Battery** → select **Unrestricted** (important on Xiaomi / Realme / Oppo / Vivo phones so background alarms fire on time).
4. Go to **Settings**, enter your RUET email & password → tap **Save Password** (stored encrypted in Android Keystore).
5. Choose your **Meal**, **Mode** (`Semi-Auto` recommended first), **Schedule Time**, **Days**, **Reminder lead time (`1–1440` min)**, and tap **Save Settings & Sync Alarms**.
6. Go back to **Overview** and tap **Dry-Run** (never spends money) and **Test Reminder** (test your notification buttons).
7. Disable your old Windows Task Scheduler task or Ubuntu/WSL bot so nothing runs twice!
