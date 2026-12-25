<div align="center">

# Private Multi-Chain Crypto Wallet Tracker
### Telegram Bot + Mobile Mini App Chart Dashboard (USD & Iranian Toman FIFO PnL)

**🇬🇧 English** | **[🇮🇷 مستندات فارسی (README.fa.md)](./README.fa.md)**

</div>

---

## Why Does This Exist? (The Gap in Existing Portfolio Trackers)

Most crypto portfolio trackers (CoinMarketCap, CoinGecko, CoinStats, DeBank, or native wallets like Phantom and Tonkeeper) fall short in four major ways—especially for Iranian holders managing multi-chain and staked positions:

1. **No True Local-Currency (Toman / IRT) Historical Cost Basis**
   Mainstream trackers only measure performance in USD (or multiply today's USD PnL by today's FX rate). In a high-inflation FX market like Iran, that gives a completely misleading picture: a token can be down **−35% in USD** while actually being **positive in Toman** because the USDT/IRT exchange rate changed between the day you bought and today. This tracker automatically fetches the **historical USDT/IRT rate on the exact date of every buy lot**, giving you true side-by-side **USD PnL** and **Toman PnL** plus your weighted average buy dollar rate.

2. **Blind to Non-EVM & Complex Staked Positions**
   Popular EVM-first trackers frequently miss or misprice:
   - **TON DeFi staking**: Staked `STON` locked inside STON.fi `ARKENSTON` NFT positions and `GEMSTON` staking rewards.
   - **Bittensor (TAO) dTAO Subnet Alpha Stakes**: Delegated alpha stakes across Bittensor subnets (which standard explorers or trackers either ignore or falsely treat as withdrawals).
   - **Solana Jupiter DCA / v0+v1 swap fills**: Accurate per-ATA fill reconstruction instead of raw SOL transfer noise.

3. **Noisy Lifetime Accounting & Manual Entry**
   Other trackers either force you to manually enter every trade or clutter your PnL with coins you sold months ago. This project runs **automatic on-chain FIFO open-positions-only accounting**: it only tracks assets currently inside your wallets and reconstructs the exact buy lots that make up your current holdings—so your dashboard stays clean, relevant, and zero-maintenance.

4. **Privacy, Zero Third-Party Cloud, and Native Telegram UX**
   Instead of handing your wallet addresses and portfolio history to a third-party SaaS app or juggling clunky web logins, everything runs **self-hosted on your own VPS**, strictly locked to a **single Telegram user ID**:
   - One tap on a Telegram button opens a mobile-first **TradingView Lightweight Charts** Mini App showing your **combined portfolio curve vs. cumulative purchase cost** (default **All** view) or individual token unit-price charts with **exact buy entry arrows** and one-tap entry zoom chips.
   - Zero financial data is ever rendered in the HTML shell; data is only returned after verifying official **Telegram WebApp HMAC-SHA256 `initData`**.

### At a Glance: Existing Tools vs. This Project

| Capability | Typical Trackers (CMC / CoinStats / Wallets) | This Project |
| --- | --- | --- |
| Dual **USD + Toman (IRT)** PnL using **purchase-day FX rates** | No (USD-only or today's FX rate) | **Yes** (automated historical + live median USDT/IRT) |
| **Solana + TON (STON.fi NFTs) + Bittensor (Subnet Alpha)** unified | Rarely / incomplete | **Yes** (all on-chain, zero manual entry) |
| **Open-positions-only FIFO** (ignores old sold coins) | Manual cleanup required | **Yes** (automatic FIFO open lots) |
| Interactive **Toman/USD price charts with on-chain buy markers** | Paid / USD-only / no auto-markers | **Yes** (TradingView Lightweight Charts, RTL Persian) |
| **100% self-hosted & single-owner Telegram Mini App** | Cloud SaaS / public accounts | **Yes** (HMAC-SHA256 `initData` + owner-only bot) |
| Automated **weekly Persian Telegram report** | Limited / English | **Yes** (scheduled weekly + on-demand refresh) |

---

## Features

- **Combined & Per-Asset Interactive Charts**:
  - Default **همه (All)** view plots the combined Toman/USD value of all currently held assets over time against a dashed stepping **cumulative purchase cost** line and green buy markers.
  - Tap any individual asset in the thumb-zone bottom dock to switch to its **unit price chart**, dashed average entry price line, and swipeable entry-lot zoom chips.
- **Mobile-First App Shell**:
  - Fixed chart stage pinned at the top while KPIs, entry chips, holdings, and buy history scroll underneath.
  - Thumb-zone bottom dock with asset switcher, view tabs (`خلاصه` / `دارایی‌ها` / `خریدها`), `تومان ⇄ $` currency toggle, and light/dark theme toggle.
- **Multi-Source Pricing & Resilience**:
  - Live USDT/IRT rate computed as the **median** across multiple independent providers to filter out thin-orderbook wicks.
  - Historical daily price & FX cache stored locally in SQLite (WAL mode) for instant loads.
- **Strict Security by Design**:
  - Bot silently ignores all Telegram users except `ALLOWED_USER_ID`.
  - All wallet addresses, bot token, user ID, TLS paths, and secrets live exclusively in a gitignored private `.env` file (`chmod 600`).
  - `httpx` INFO logging is disabled so Telegram Bot API token URLs never appear in server logs.

---

## Quick Setup

### 1. Clone & Install Dependencies

```bash
git clone https://github.com/emadbagheri96/crypto-wallet-tracker.git
cd crypto-wallet-tracker
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Configure Private Settings (`.env`)

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env` and fill in your private values:

| Variable | Description |
| --- | --- |
| `TELEGRAM_WALLET_BOT_TOKEN` | Bot token from `@BotFather` |
| `ALLOWED_USER_ID` | Your numeric Telegram user ID (strict single-owner lock) |
| `SOL_ADDRESS` | Your Solana wallet address |
| `TON_ADDRESS` | Your TON wallet address |
| `TAO_ADDRESS` | Your Bittensor (SS58) wallet address |
| `APP_PUBLIC_URL` | Public HTTPS URL for the Telegram Mini App (e.g., `https://your-domain.example:8443`) |
| `REQUIRE_TG_WEBAPP_INITDATA` | Set `true` in production to enforce Telegram HMAC-SHA256 verification |
| `TLS_CERT_PATH` / `TLS_KEY_PATH` | Paths to TLS certificate and private key (e.g., Let's Encrypt) |
| `AUTH_SECRET` | Random 64-char hex secret (`python3 -c "import secrets; print(secrets.token_hex(32))"`) |

> **Note:** You can store your private `.env` file anywhere outside the repository and point to it via `WALLET_TRACKER_ENV_FILE=/path/to/private.env`.

### 3. Run Initial On-Chain Sync (Optional)

```bash
.venv/bin/python cli_sync.py
```

### 4. Start the Bot + HTTPS Dashboard

```bash
.venv/bin/python main.py
```

### 5. Run as a `systemd` Service (Ubuntu/Debian)

Create `/etc/systemd/system/wallet-tracker.service`:

```ini
[Unit]
Description=Private Telegram Wallet Tracker & Chart Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/wallet-tracker
ExecStart=/opt/wallet-tracker/.venv/bin/python /opt/wallet-tracker/main.py
Restart=always
RestartSec=5
MemoryMax=250M

[Install]
WantedBy=multi-user.target
```

Then enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now wallet-tracker.service
```

---

## Architecture

| File | Responsibility |
| --- | --- |
| `config.py` | Loads & validates all private settings from `.env` (zero hardcoded secrets) |
| `wallets.py` | On-chain balances, staked positions, and FIFO open buy-lot history (Solana, TON, Bittensor) |
| `prices.py` | Live median USD/IRT pricing + historical daily crypto & FX rate fetcher |
| `portfolio.py` | Open-positions USD/IRT PnL engine & combined/per-asset TradingView chart builder |
| `db.py` | Async SQLite (WAL) persistence for buy lots, price cache, snapshots, and auth sessions |
| `bot.py` | Owner-only Persian Telegram bot, inline Mini App button, and weekly Friday scheduler |
| `web.py` | `aiohttp` HTTPS server enforcing Telegram WebApp HMAC-SHA256 `initData` verification |
| `static/dashboard.html` | Self-contained Persian RTL mobile-app UI built on TradingView Lightweight Charts |
| `main.py` | Combined async entrypoint running the web server and Telegram bot together |

---

## Disclaimer

This software is provided for personal portfolio tracking and informational purposes only and is not financial advice. Never commit your `.env` file, TLS private keys, or SQLite database to version control.
