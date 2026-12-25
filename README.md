# Private Multi-Chain Crypto Wallet Tracker (Telegram Bot + Mini App Dashboard)

A self-hosted, single-owner Persian Telegram bot and interactive TradingView chart Mini App for tracking USD & Toman (IRT) PnL across **Solana**, **TON** (including STON.fi staked positions), and **Bittensor (TAO)** (including subnet alpha stakes).

## Features

- **Open-Positions-Only FIFO PnL**: Automatically derives exact on-chain entry dates, USD unit prices, and historical USD/IRT exchange rates for currently held assets (ignoring previously withdrawn tokens).
- **USD & Toman (IRT) Dual Accounting**: Live median USDT/IRT rate across multiple providers + historical daily rates.
- **Strict Single-Owner Security**:
  - Bot silently ignores every Telegram user except `ALLOWED_USER_ID`.
  - Web dashboard HTML contains zero financial data; `POST /api/dashboard` requires official Telegram WebApp HMAC-SHA256 `initData` signed for `ALLOWED_USER_ID`.
  - All personal wallet addresses, bot token, user ID, and server TLS paths live strictly inside a gitignored `.env` file (`chmod 600`).
- **Mobile-First Telegram Mini App**:
  - Default **همه** view plots combined portfolio value over time vs. stepping cumulative purchase cost with buy markers.
  - Tap individual assets to switch to unit price charts and entry zoom chips.
  - Fixed chart stage at top + scrollable lower sheet + thumb-zone bottom navigation dock with light/dark theme and تومان ⇄ USD toggle.
- **Automated Schedule**: Weekly Friday report (`Asia/Tehran`) + periodic 6-hour snapshots stored in SQLite (WAL mode).

## Quick Setup

1. **Create a virtual environment & install dependencies**

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. **Create your private configuration file (`.env`)**

   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

   Edit `.env` and fill in your personal values:
   - `TELEGRAM_WALLET_BOT_TOKEN`
   - `ALLOWED_USER_ID`
   - `SOL_ADDRESS`, `TON_ADDRESS`, `TAO_ADDRESS`
   - `APP_PUBLIC_URL`, `TLS_CERT_PATH`, `TLS_KEY_PATH`, `AUTH_SECRET`

   > **Tip:** You can also point to an env file stored outside the repo via `WALLET_TRACKER_ENV_FILE=/path/to/private.env`.

3. **Run initial sync (optional)**

   ```bash
   .venv/bin/python cli_sync.py
   ```

4. **Start the bot + HTTPS dashboard**

   ```bash
   .venv/bin/python main.py
   ```

## Architecture

| File | Purpose |
| --- | --- |
| `config.py` | Loads & validates all private settings from `.env` (no hardcoded secrets) |
| `wallets.py` | On-chain holdings & FIFO open buy-lot history for Solana, TON, and Bittensor |
| `prices.py` | Live median USD/IRT rate + historical daily crypto & IRT price cache |
| `portfolio.py` | Open-position PnL calculation & combined/per-asset chart series builder |
| `db.py` | Async SQLite WAL storage for lots, price cache, snapshots, and sessions |
| `bot.py` | Owner-only Telegram bot commands, Persian reports, and weekly scheduler |
| `web.py` | `aiohttp` HTTPS server enforcing Telegram WebApp `initData` HMAC verification |
| `static/dashboard.html` | Self-contained Persian RTL mobile-app chart dashboard (TradingView Lightweight Charts) |
| `main.py` | Combined async entrypoint running the web server and Telegram bot |
