import asyncio
import datetime
import logging
from typing import Optional

import aiohttp

import db

logger = logging.getLogger(__name__)

STABLE_SYMBOLS = {"USDC", "USDT", "USD₮", "JUSDT", "DAI", "BUSD"}
DEFAULT_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; WalletTracker/1.0)"}

COINGECKO_IDS = {
    "SOL": "solana",
    "TON": "the-open-network",
    "TAO": "bittensor",
}

GATE_PAIRS = {
    "USELESS": "USELESS_USDT",
    "POPCAT": "POPCAT_USDT",
    "NOT": "NOT_USDT",
    "DOGS": "DOGS_USDT",
}

TON_JETTON_ADDRS = {
    "STON": "0:3690254dc15b2297610cda60744a45f2b710aa4234b89adb630e99d79b01bd4f",
    "NOT": "0:2f956143c461769579baef2e32cc2d7bc18283f40d20bb03e432cd603ac33ffc",
    "DOGS": "0:afc49cb8786f21c87045b19ede78fc6b46c51048513f8e9a6d44060199c1bf0c",
    "GEMSTON": "0:678069a8f15c0e405593949c0e657d768186e21704d8b3f5f815f552f8c7a3de",
}

_FAILED_TON_TOKENS: set[str] = set()


async def _get_json(
    session: aiohttp.ClientSession, url: str, timeout: float = 15.0
) -> Optional[object]:
    try:
        async with session.get(
            url, headers=DEFAULT_HEADERS, timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            if resp.status != 200:
                logger.warning("HTTP %s for %s", resp.status, url)
                return None
            return await resp.json(content_type=None)
    except Exception as exc:
        logger.warning("GET failed for %s: %s", url, exc)
        return None


async def fetch_live_usd_irt(session: aiohttp.ClientSession) -> float:
    """Return live USDT/USD price in Toman (IRT) using median of reliable sources."""
    samples: list[float] = []

    # Source 1: Dastyar USD (tracks TGJU live market, in Toman)
    data = await _get_json(session, "https://api.dastyar.io/express/financial-item", timeout=8)
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("key") == "usd":
                val = float(item.get("priceFloat") or item.get("price") or 0)
                if val > 10000:
                    samples.append(val)
                    break

    # Source 2: TGJU crypto-tether-irr (Rials -> divide by 10 for Toman)
    data = await _get_json(
        session,
        "https://api.tgju.org/v1/market/indicator/summary-table-data/crypto-tether-irr?length=5&start=0",
        timeout=10,
    )
    if isinstance(data, dict):
        for row in data.get("data") or []:
            try:
                irr = float(str(row[3]).replace(",", "").strip())
                if irr > 100000:
                    samples.append(irr / 10.0)
                    break
            except Exception:
                continue

    # Source 3: Exir USDT-IRT (in Toman)
    data = await _get_json(session, "https://api.exir.io/v2/ticker?symbol=usdt-irt", timeout=8)
    if isinstance(data, dict) and data.get("last"):
        val = float(data["last"])
        if val > 10000:
            samples.append(val)

    if samples:
        samples.sort()
        return samples[len(samples) // 2]

    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    cached = await db.get_price_for_date("USD_IRT", today)
    if cached and cached > 10000:
        return cached
    raise RuntimeError("Could not fetch live USD/IRT rate from any source")


async def sync_historical_usd_irt(session: aiohttp.ClientSession) -> None:
    """Fetch historical USDT/USD -> Toman (IRT) rates from TGJU and cache them."""
    existing = await db.get_price_series("USD_IRT")
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    # Refresh if cache empty or stale (> 1 day behind)
    last_date = max(existing.keys()) if existing else ""
    if len(existing) > 1000 and last_date >= (
        datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
    ).strftime("%Y-%m-%d"):
        live = await fetch_live_usd_irt(session)
        await db.upsert_prices("USD_IRT", [(today, live)])
        return

    merged: dict[str, float] = {}
    # Load dollar first as fallback for days tether isn't present
    for slug in ("price_dollar_rl", "crypto-tether-irr"):
        url = f"https://api.tgju.org/v1/market/indicator/summary-table-data/{slug}?length=1500&start=0"
        data = await _get_json(session, url, timeout=20)
        if not isinstance(data, dict):
            continue
        for row in data.get("data") or []:
            try:
                d_raw = str(row[6]).strip().replace("/", "-")
                if len(d_raw) != 10:
                    continue
                close_irr = float(str(row[3]).replace(",", "").strip())
                if close_irr > 100000:
                    merged[d_raw] = close_irr / 10.0
            except Exception:
                continue

    try:
        live = await fetch_live_usd_irt(session)
        merged[today] = live
    except Exception as exc:
        logger.warning("Failed to append live USD/IRT: %s", exc)

    if merged:
        await db.upsert_prices("USD_IRT", sorted(merged.items()))
        logger.info("Cached %d USD_IRT daily rates", len(merged))


async def _fetch_kucoin_daily(
    session: aiohttp.ClientSession, pair: str, start_ts: int, end_ts: int
) -> dict[str, float]:
    out: dict[str, float] = {}
    # KuCoin returns max 1500 candles per call
    cur_end = end_ts
    while cur_end > start_ts:
        cur_start = max(start_ts, cur_end - 1400 * 86400)
        url = (
            f"https://api.kucoin.com/api/v1/market/candles"
            f"?type=1day&symbol={pair}&startAt={cur_start}&endAt={cur_end}"
        )
        data = await _get_json(session, url, timeout=15)
        rows = data.get("data", []) if isinstance(data, dict) else []
        if not rows:
            break
        for r in rows:
            try:
                ts = int(r[0])
                close = float(r[2])
                if close > 0:
                    d_str = datetime.datetime.fromtimestamp(
                        ts, datetime.timezone.utc
                    ).strftime("%Y-%m-%d")
                    out[d_str] = close
            except Exception:
                continue
        cur_end = cur_start - 86400
    return out


async def _fetch_yahoo_daily(
    session: aiohttp.ClientSession, symbol: str
) -> dict[str, float]:
    out: dict[str, float] = {}
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5y&interval=1d"
    data = await _get_json(session, url, timeout=15)
    try:
        res = data["chart"]["result"][0]
        timestamps = res.get("timestamp") or []
        closes = res["indicators"]["quote"][0].get("close") or []
        for ts, cl in zip(timestamps, closes):
            if cl is not None and cl > 0:
                d_str = datetime.datetime.fromtimestamp(
                    int(ts), datetime.timezone.utc
                ).strftime("%Y-%m-%d")
                out[d_str] = float(cl)
    except Exception:
        pass
    return out


async def _fetch_tonapi_chart(
    session: aiohttp.ClientSession, token: str, start_ts: int, end_ts: int
) -> dict[str, float]:
    out: dict[str, float] = {}
    window = 180 * 86400
    cur_start = start_ts
    while cur_start < end_ts:
        cur_end = min(end_ts, cur_start + window)
        url = (
            f"https://tonapi.io/v2/rates/chart?token={token}&currency=usd"
            f"&start_date={cur_start}&end_date={cur_end}&points_count=200"
        )
        data = None
        for attempt, delay in enumerate((0.0, 1.5, 3.0)):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                async with session.get(
                    url, headers=DEFAULT_HEADERS, timeout=aiohttp.ClientTimeout(total=15.0)
                ) as resp:
                    if resp.status == 429:
                        logger.debug("TonAPI 429 on %s (attempt %d)", token[:12], attempt + 1)
                        continue
                    if resp.status != 200:
                        logger.warning("HTTP %s for %s", resp.status, url)
                        break
                    data = await resp.json(content_type=None)
                    break
            except Exception as exc:
                logger.warning("GET failed for %s: %s", url, exc)
        pts = data.get("points", []) if isinstance(data, dict) else []
        for pt in pts:
            try:
                ts, price = int(pt[0]), float(pt[1])
                if price > 0:
                    d_str = datetime.datetime.fromtimestamp(
                        ts, datetime.timezone.utc
                    ).strftime("%Y-%m-%d")
                    out[d_str] = price
            except Exception:
                continue
        cur_start = cur_end
        await asyncio.sleep(1.1)
    return out


async def _fetch_gate_daily(
    session: aiohttp.ClientSession, pair: str
) -> dict[str, float]:
    out: dict[str, float] = {}
    url = f"https://api.gateio.ws/api/v4/spot/candlesticks?currency_pair={pair}&interval=1d&limit=1000"
    data = await _get_json(session, url, timeout=15)
    if not isinstance(data, list):
        return out
    for r in data:
        try:
            ts = int(r[0])
            close = float(r[2])
            if close > 0:
                d_str = datetime.datetime.fromtimestamp(
                    ts, datetime.timezone.utc
                ).strftime("%Y-%m-%d")
                out[d_str] = close
        except Exception:
            continue
    return out


async def fetch_live_crypto_usd(session: aiohttp.ClientSession) -> dict[str, float]:
    """Fetch live USD prices for SOL, TON, TAO with fallbacks."""
    prices: dict[str, float] = {}
    ids = ",".join(COINGECKO_IDS.values())
    cg = await _get_json(
        session,
        f"https://api.coingecko.com/api/v3/simple/price?ids={ids}&vs_currencies=usd",
        timeout=10,
    )
    if isinstance(cg, dict):
        for sym, cg_id in COINGECKO_IDS.items():
            val = cg.get(cg_id, {}).get("usd")
            if val and float(val) > 0:
                prices[sym] = float(val)

    # Fallbacks for any missing symbol
    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    if "SOL" not in prices:
        d = await _fetch_kucoin_daily(session, "SOL-USDT", now - 5 * 86400, now)
        if d:
            prices["SOL"] = d[max(d.keys())]
    if "TAO" not in prices:
        d = await _fetch_kucoin_daily(session, "TAO-USDT", now - 5 * 86400, now)
        if d:
            prices["TAO"] = d[max(d.keys())]
    if "TON" not in prices:
        d = await _fetch_tonapi_chart(session, "ton", now - 3 * 86400, now)
        if d:
            prices["TON"] = d[max(d.keys())]

    # Last resort: latest cached
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    for sym in ("SOL", "TON", "TAO"):
        if sym not in prices:
            c = await db.get_price_for_date(f"USD_{sym}", today)
            if c:
                prices[sym] = c
    return prices


async def sync_historical_crypto_prices(session: aiohttp.ClientSession) -> None:
    """Sync historical daily USD prices for SOL, TON, TAO, and key jettons/tokens."""
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_ts = int(now_dt.timestamp())
    start_ts = int(datetime.datetime(2023, 8, 1, tzinfo=datetime.timezone.utc).timestamp())
    two_days_ago = (now_dt - datetime.timedelta(days=2)).strftime("%Y-%m-%d")

    async def needs_full(series: str, min_rows: int = 500) -> bool:
        s = await db.get_price_series(series)
        if len(s) < min_rows:
            return True
        return max(s.keys()) < two_days_ago

    # SOL
    if await needs_full("USD_SOL"):
        sol_data = await _fetch_kucoin_daily(session, "SOL-USDT", start_ts, now_ts)
        if not sol_data:
            sol_data = await _fetch_yahoo_daily(session, "SOL-USD")
        if sol_data:
            await db.upsert_prices("USD_SOL", sorted(sol_data.items()))
            logger.info("Cached %d USD_SOL daily rates", len(sol_data))

    # TAO
    if await needs_full("USD_TAO"):
        tao_data = await _fetch_kucoin_daily(session, "TAO-USDT", start_ts, now_ts)
        if not tao_data:
            tao_data = await _fetch_yahoo_daily(session, "TAO22974-USD")
        if tao_data:
            await db.upsert_prices("USD_TAO", sorted(tao_data.items()))
            logger.info("Cached %d USD_TAO daily rates", len(tao_data))

    # TON
    if await needs_full("USD_TON"):
        ton_data = await _fetch_tonapi_chart(session, "ton", start_ts, now_ts)
        if not ton_data:
            # Kraken fallback (covers 2025+)
            kr = await _get_json(
                session, "https://api.kraken.com/0/public/OHLC?pair=TONUSD&interval=1440"
            )
            if isinstance(kr, dict):
                rows = kr.get("result", {}).get("TONUSD", [])
                for r in rows:
                    d_str = datetime.datetime.fromtimestamp(
                        int(r[0]), datetime.timezone.utc
                    ).strftime("%Y-%m-%d")
                    ton_data[d_str] = float(r[4])
        if ton_data:
            await db.upsert_prices("USD_TON", sorted(ton_data.items()))
            logger.info("Cached %d USD_TON daily rates", len(ton_data))

    # Gate pairs (USELESS, POPCAT, NOT, DOGS)
    for sym, pair in GATE_PAIRS.items():
        if await needs_full(f"USD_{sym}", min_rows=100):
            gd = await _fetch_gate_daily(session, pair)
            if gd:
                await db.upsert_prices(f"USD_{sym}", sorted(gd.items()))
                logger.info("Cached %d USD_%s daily rates", len(gd), sym)

    # STON daily historical chart from TonAPI (for TON wallet main open position)
    if await needs_full("USD_STON", min_rows=200):
        ston_start = int(datetime.datetime(2024, 6, 1, tzinfo=datetime.timezone.utc).timestamp())
        ston_data = await _fetch_tonapi_chart(session, TON_JETTON_ADDRS["STON"], ston_start, now_ts)
        if ston_data:
            await db.upsert_prices("USD_STON", sorted(ston_data.items()))
            logger.info("Cached %d USD_STON daily rates", len(ston_data))

    # Update today's live prices in cache too
    live = await fetch_live_crypto_usd(session)
    today = now_dt.strftime("%Y-%m-%d")
    for sym, p in live.items():
        await db.upsert_prices(f"USD_{sym}", [(today, p)])


async def get_historical_token_usd(
    session: aiohttp.ClientSession, asset: str, date_str: str, jetton_addr: Optional[str] = None
) -> float:
    """Get historical USD price for an asset on a given YYYY-MM-DD date."""
    sym = asset.upper().replace("USD₮", "USDT")
    if sym in STABLE_SYMBOLS:
        return 1.0
    if sym == "JUSDT":
        return 1.0

    cached = await db.get_price_for_date(f"USD_{sym}", date_str)
    if cached is not None and cached > 0:
        return cached

    # Try fetching TON jetton historical chart if we have address
    addr = jetton_addr or TON_JETTON_ADDRS.get(sym)
    if addr and addr not in _FAILED_TON_TOKENS:
        now_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        start_ts = int(datetime.datetime(2023, 8, 1, tzinfo=datetime.timezone.utc).timestamp())
        chart = await _fetch_tonapi_chart(session, addr, start_ts, now_ts)
        if chart:
            await db.upsert_prices(f"USD_{sym}", sorted(chart.items()))
            cached = await db.get_price_for_date(f"USD_{sym}", date_str)
            if cached is not None and cached > 0:
                return cached
        else:
            _FAILED_TON_TOKENS.add(addr)

    return 0.0
