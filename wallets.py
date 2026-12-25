import asyncio
import datetime
import hashlib
import logging
import re
from typing import Any, Optional

import aiohttp

import config
import db
import prices

logger = logging.getLogger(__name__)

SOL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SOL_TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

SOL_STABLE_MINTS = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}

B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# twox128("System") + twox128("Account")
TAO_SYSTEM_ACCOUNT_PREFIX = "0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9"
# twox128("Timestamp") + twox128("Now")
TAO_TIMESTAMP_KEY = "0xf0c365c3cf59d671eb72da0e7a4113c49f1f0515f462cdcf84e0f1d6045dfcbb"

MIN_HOLDING_USD = 1.0


def _b58decode(s: str) -> bytes:
    n = 0
    for c in s:
        n = n * 58 + B58_ALPHABET.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def _decode_compact(data: bytes, pos: int) -> tuple[int, int]:
    mode = data[pos] & 0b11
    if mode == 0:
        return data[pos] >> 2, pos + 1
    if mode == 1:
        return int.from_bytes(data[pos : pos + 2], "little") >> 2, pos + 2
    if mode == 2:
        return int.from_bytes(data[pos : pos + 4], "little") >> 2, pos + 4
    nbytes = (data[pos] >> 2) + 4
    return int.from_bytes(data[pos + 1 : pos + 1 + nbytes], "little"), pos + 1 + nbytes


def _decode_stake_info(hex_str: Optional[str]) -> list[dict[str, Any]]:
    if not hex_str or len(hex_str) < 4:
        return []
    data = bytes.fromhex(hex_str[2:] if hex_str.startswith("0x") else hex_str)
    if not data:
        return []
    count, pos = _decode_compact(data, 0)
    stakes: list[dict[str, Any]] = []
    for _ in range(count):
        if pos + 64 >= len(data):
            break
        hotkey = data[pos : pos + 32].hex()
        pos += 32
        coldkey = data[pos : pos + 32].hex()
        pos += 32
        netuid, pos = _decode_compact(data, pos)
        stake, pos = _decode_compact(data, pos)
        locked, pos = _decode_compact(data, pos)
        emission, pos = _decode_compact(data, pos)
        tao_emission, pos = _decode_compact(data, pos)
        drain, pos = _decode_compact(data, pos)
        is_registered = data[pos] if pos < len(data) else 0
        pos += 1
        stakes.append(
            {
                "hotkey": hotkey,
                "coldkey": coldkey,
                "netuid": netuid,
                "stake_rao": stake,
                "stake_alpha": stake / 1e9,
                "locked": locked / 1e9,
                "emission": emission,
                "tao_emission": tao_emission,
                "drain": drain,
                "is_registered": bool(is_registered),
            }
        )
    return stakes


def _fifo_consume(lots: list[dict[str, Any]], sell_amt: float) -> None:
    """Remove sold amount from oldest open lots (FIFO), scaling cost proportionally."""
    rem = sell_amt
    while rem > 1e-9 and lots:
        head = lots[0]
        if head["amount"] <= rem + 1e-9:
            rem -= head["amount"]
            lots.pop(0)
        else:
            keep_ratio = (head["amount"] - rem) / head["amount"]
            head["amount"] -= rem
            head["usd_value"] *= keep_ratio
            head["irt_value"] *= keep_ratio
            rem = 0.0


def _date_str(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")


async def _rpc_call(
    session: aiohttp.ClientSession,
    url: str,
    method: str,
    params: list[Any],
    retries: int = 4,
    timeout: float = 20.0,
) -> Any:
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    for attempt in range(retries):
        try:
            async with session.post(
                url,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status == 429:
                    wait_s = (1.5, 2.5, 4.0, 6.0)[min(attempt, 3)]
                    await asyncio.sleep(wait_s)
                    continue
                if resp.status != 200:
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                data = await resp.json(content_type=None)
                if isinstance(data, dict) and "error" in data:
                    err_msg = str(data["error"])
                    if "429" in err_msg or "Too many" in err_msg:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    logger.debug("RPC error %s %s: %s", url, method, err_msg)
                    return None
                return data.get("result") if isinstance(data, dict) else None
        except Exception as exc:
            if attempt == retries - 1:
                logger.warning("RPC failed %s %s: %s", url, method, exc)
            await asyncio.sleep(0.6 * (attempt + 1))
    return None


async def _ton_get(
    session: aiohttp.ClientSession, path: str, retries: int = 4, timeout: float = 15.0
) -> Optional[dict[str, Any]]:
    url = f"{config.TON_API_BASE}{path}"
    for attempt in range(retries):
        try:
            async with session.get(
                url,
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status == 429:
                    await asyncio.sleep(1.3 * (attempt + 1))
                    continue
                if resp.status != 200:
                    logger.warning("TonAPI HTTP %s for %s", resp.status, path)
                    return None
                return await resp.json(content_type=None)
        except Exception as exc:
            if attempt == retries - 1:
                logger.warning("TonAPI failed %s: %s", path, exc)
            await asyncio.sleep(0.6 * (attempt + 1))
    return None


# ==========================
# 1. SOLANA (Open Positions Only)
# ==========================
async def fetch_solana_holdings(
    session: aiohttp.ClientSession, sol_usd: float
) -> dict[str, Any]:
    bal_res = await _rpc_call(session, config.SOL_RPC_URL, "getBalance", [config.SOL_ADDRESS])
    sol_amt = (bal_res.get("value", 0) / 1e9) if isinstance(bal_res, dict) else 0.0

    token_accounts: list[tuple[str, str, float]] = []
    for prog_id in (SOL_TOKEN_PROGRAM, SOL_TOKEN_2022_PROGRAM):
        res = await _rpc_call(
            session,
            config.SOL_RPC_URL,
            "getTokenAccountsByOwner",
            [config.SOL_ADDRESS, {"programId": prog_id}, {"encoding": "jsonParsed"}],
        )
        for item in (res or {}).get("value", []):
            try:
                ata = item["pubkey"]
                info = item["account"]["data"]["parsed"]["info"]
                amt = float(info["tokenAmount"]["uiAmount"] or 0)
                if amt > 0:
                    token_accounts.append((ata, info["mint"], amt))
            except Exception:
                continue

    holdings: list[dict[str, Any]] = []
    if sol_amt * sol_usd >= MIN_HOLDING_USD:
        holdings.append(
            {
                "chain": "solana",
                "symbol": "SOL",
                "name": "Solana",
                "mint": "SOL",
                "ata": config.SOL_ADDRESS,
                "amount": sol_amt,
                "price_usd": sol_usd,
                "value_usd": sol_amt * sol_usd,
                "staked": False,
            }
        )

    mints = [m for _, m, _ in token_accounts]
    mint_info: dict[str, dict[str, Any]] = {}
    if mints:
        for i in range(0, len(mints), 30):
            chunk = ",".join(mints[i : i + 30])
            url = f"https://api.dexscreener.com/tokens/v1/solana/{chunk}"
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                    if resp.status == 200:
                        pairs = await resp.json(content_type=None)
                        if isinstance(pairs, list):
                            for p in pairs:
                                m = p.get("baseToken", {}).get("address")
                                liq = float(p.get("liquidity", {}).get("usd") or 0)
                                price = float(p.get("priceUsd") or 0)
                                if m and price > 0:
                                    prev = mint_info.get(m)
                                    if not prev or liq > prev["liq"]:
                                        mint_info[m] = {
                                            "symbol": p["baseToken"].get("symbol", m[:6]),
                                            "name": p["baseToken"].get("name", ""),
                                            "price": price,
                                            "liq": liq,
                                        }
            except Exception as exc:
                logger.warning("DexScreener error: %s", exc)

    for ata, mint, amt in token_accounts:
        if mint in SOL_STABLE_MINTS:
            val = amt
            if val >= MIN_HOLDING_USD:
                holdings.append(
                    {
                        "chain": "solana",
                        "symbol": SOL_STABLE_MINTS[mint],
                        "name": SOL_STABLE_MINTS[mint],
                        "mint": mint,
                        "ata": ata,
                        "amount": amt,
                        "price_usd": 1.0,
                        "value_usd": val,
                        "staked": False,
                    }
                )
            continue
        info = mint_info.get(mint)
        if not info or info["liq"] < 1000:
            continue
        val = amt * info["price"]
        if val >= MIN_HOLDING_USD:
            holdings.append(
                {
                    "chain": "solana",
                    "symbol": info["symbol"],
                    "name": info["name"],
                    "mint": mint,
                    "ata": ata,
                    "amount": amt,
                    "price_usd": info["price"],
                    "value_usd": val,
                    "staked": False,
                }
            )

    holdings.sort(key=lambda x: x["value_usd"], reverse=True)
    total_usd = sum(h["value_usd"] for h in holdings)
    return {
        "chain": "solana",
        "address": config.SOL_ADDRESS,
        "total_usd": total_usd,
        "holdings": holdings,
    }


async def sync_solana_open_lots(
    session: aiohttp.ClientSession, sol_holdings: dict[str, Any]
) -> int:
    """Trace exact FIFO open buy lots ONLY for currently held Solana assets (>= $1)."""
    holdings = sol_holdings.get("holdings") or []
    # Check if latest signature of wallet changed since last open-lot sync
    top_sigs = await _rpc_call(
        session, config.SOL_RPC_URL, "getSignaturesForAddress", [config.SOL_ADDRESS, {"limit": 1}]
    )
    latest_sig = top_sigs[0]["signature"] if isinstance(top_sigs, list) and top_sigs else ""
    prev_sig = await db.get_sync_state("sol_open_sig")
    if latest_sig and prev_sig == latest_sig:
        existing = await db.get_all_tx_events("solana")
        if existing:
            return 0

    all_open_events: list[dict[str, Any]] = []

    for h in holdings:
        sym = h["symbol"]
        mint = h.get("mint", "")
        ata = h.get("ata", "")
        cur_amt = float(h["amount"])

        if mint == "SOL":
            # Small remaining native SOL gas balance -> value at latest tx date or today
            today_ts = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
            d_str = _date_str(today_ts)
            if top_sigs and top_sigs[0].get("blockTime"):
                today_ts = int(top_sigs[0]["blockTime"])
                d_str = _date_str(today_ts)
            p_usd = await prices.get_historical_token_usd(session, "SOL", d_str) or h["price_usd"]
            irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0
            u_val = cur_amt * p_usd
            all_open_events.append(
                {
                    "chain": "solana",
                    "tx_hash": f"sol-bal-{d_str}",
                    "timestamp": today_ts,
                    "date_str": d_str,
                    "direction": "deposit",
                    "asset": "SOL",
                    "amount": cur_amt,
                    "usd_price": p_usd,
                    "usd_value": u_val,
                    "irt_rate": irt_r,
                    "irt_value": u_val * irt_r,
                    "note": "موجودی فعلی SOL",
                }
            )
            continue

        if not ata:
            continue

        sigs = await _rpc_call(
            session, config.SOL_RPC_URL, "getSignaturesForAddress", [ata, {"limit": 60}]
        )
        if not isinstance(sigs, list) or not sigs:
            continue

        valid_sigs = [s for s in reversed(sigs) if not s.get("err")]
        logger.info("Solana open lots: scanning %d txs for %s", len(valid_sigs), sym)

        open_lots: list[dict[str, Any]] = []
        for s in valid_sigs:
            sig = s["signature"]
            await asyncio.sleep(0.8)
            tx = await _rpc_call(
                session,
                config.SOL_RPC_URL,
                "getTransaction",
                [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                retries=4,
                timeout=15.0,
            )
            if not tx or not isinstance(tx, dict):
                continue
            meta = tx.get("meta")
            if not meta or meta.get("err"):
                continue
            ts = int(tx.get("blockTime") or s.get("blockTime") or 0)
            if not ts:
                continue

            pre_t = sum(
                float(b.get("uiTokenAmount", {}).get("uiAmount") or 0)
                for b in (meta.get("preTokenBalances") or [])
                if b.get("owner") == config.SOL_ADDRESS and b.get("mint") == mint
            )
            post_t = sum(
                float(b.get("uiTokenAmount", {}).get("uiAmount") or 0)
                for b in (meta.get("postTokenBalances") or [])
                if b.get("owner") == config.SOL_ADDRESS and b.get("mint") == mint
            )
            tok_delta = post_t - pre_t
            if abs(tok_delta) < 1e-6:
                continue

            if tok_delta < 0:
                _fifo_consume(open_lots, abs(tok_delta))
                continue

            # Positive buy/inflow of held token
            d_str = _date_str(ts)
            irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0

            # Compute USD cost: prefer actual SOL/USDC spent in same tx if direct swap, else historical token price
            raw_keys = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
            keys = [k["pubkey"] if isinstance(k, dict) else k for k in raw_keys]
            sol_spent = 0.0
            if config.SOL_ADDRESS in keys:
                w_idx = keys.index(config.SOL_ADDRESS)
                fee = meta.get("fee", 0) if w_idx == 0 else 0
                sol_net = (meta["postBalances"][w_idx] - meta["preBalances"][w_idx] + fee) / 1e9
                if sol_net < -0.005:
                    sol_spent = abs(sol_net)

            stable_spent = 0.0
            for smint in SOL_STABLE_MINTS:
                s_pre = sum(
                    float(b.get("uiTokenAmount", {}).get("uiAmount") or 0)
                    for b in (meta.get("preTokenBalances") or [])
                    if b.get("owner") == config.SOL_ADDRESS and b.get("mint") == smint
                )
                s_post = sum(
                    float(b.get("uiTokenAmount", {}).get("uiAmount") or 0)
                    for b in (meta.get("postTokenBalances") or [])
                    if b.get("owner") == config.SOL_ADDRESS and b.get("mint") == smint
                )
                if s_post - s_pre < -0.1:
                    stable_spent += abs(s_post - s_pre)

            if stable_spent > 0.1:
                usd_val = stable_spent
                usd_price = usd_val / tok_delta
            elif sol_spent > 0.005:
                sol_p = await prices.get_historical_token_usd(session, "SOL", d_str)
                usd_val = sol_spent * sol_p
                usd_price = usd_val / tok_delta
            else:
                # DCA fill where SOL left wallet earlier when opening DCA -> use exact daily token USD price!
                usd_price = await prices.get_historical_token_usd(session, sym, d_str)
                if usd_price <= 0:
                    usd_price = float(h["price_usd"])
                usd_val = tok_delta * usd_price

            open_lots.append(
                {
                    "chain": "solana",
                    "tx_hash": sig,
                    "timestamp": ts,
                    "date_str": d_str,
                    "direction": "deposit",
                    "asset": sym,
                    "amount": tok_delta,
                    "usd_price": usd_price,
                    "usd_value": usd_val,
                    "irt_rate": irt_r,
                    "irt_value": usd_val * irt_r,
                    "note": f"خرید {sym}",
                }
            )

        # Keep lots consistent with current held amount
        lot_sum = sum(l["amount"] for l in open_lots)
        if lot_sum > 0 and abs(lot_sum - cur_amt) / max(cur_amt, 1e-9) > 0.02:
            scale = cur_amt / lot_sum
            for l in open_lots:
                l["amount"] *= scale
                l["usd_value"] *= scale
                l["irt_value"] *= scale

        all_open_events.extend(open_lots)

    await db.clear_tx_events_for_chain("solana")
    inserted = await db.insert_tx_events(all_open_events)
    if latest_sig:
        await db.set_sync_state("sol_open_sig", latest_sig)
    logger.info("Solana open lots synced: %d active lots", inserted)
    return inserted


# ==========================
# 2. TON (Open Positions Only: STON staked+liquid, GEMSTON reward, TON remaining)
# ==========================
async def fetch_ton_holdings(
    session: aiohttp.ClientSession, ton_usd: float
) -> dict[str, Any]:
    acc = await _ton_get(session, f"/accounts/{config.TON_ADDRESS}")
    ton_amt = (int(acc.get("balance", 0)) / 1e9) if acc else 0.0
    wallet_raw = acc.get("address", "") if acc else ""

    holdings: list[dict[str, Any]] = []
    if ton_amt * ton_usd >= MIN_HOLDING_USD:
        holdings.append(
            {
                "chain": "ton",
                "symbol": "TON",
                "name": "Toncoin",
                "amount": ton_amt,
                "price_usd": ton_usd,
                "value_usd": ton_amt * ton_usd,
                "staked": False,
            }
        )

    ston_price_usd = 0.0
    jettons_data = await _ton_get(session, f"/accounts/{config.TON_ADDRESS}/jettons?currencies=usd")
    for b in (jettons_data or {}).get("balances", []):
        j = b.get("jetton") or {}
        if j.get("verification") != "whitelist":
            continue
        sym = j.get("symbol", "")
        dec = int(j.get("decimals", 9))
        amt = int(b.get("balance", 0)) / (10**dec)
        p_usd = float(b.get("price", {}).get("prices", {}).get("USD") or 0)
        if sym == "STON" and p_usd > 0:
            ston_price_usd = p_usd
        val = amt * p_usd
        if val >= MIN_HOLDING_USD:
            holdings.append(
                {
                    "chain": "ton",
                    "symbol": sym,
                    "name": j.get("name", sym),
                    "amount": amt,
                    "price_usd": p_usd,
                    "value_usd": val,
                    "staked": False,
                }
            )

    # Active STON.fi staked positions from ARKENSTON NFTs
    nfts_data = await _ton_get(session, f"/accounts/{config.TON_ADDRESS}/nfts?limit=100")
    staked_ston_total = 0.0
    staked_positions = 0
    for nft in (nfts_data or {}).get("nft_items", []):
        meta = nft.get("metadata") or {}
        col_name = str((nft.get("collection") or {}).get("name") or "")
        item_name = str(meta.get("name") or "")
        if "ARKENSTON" not in col_name.upper() and "ARKENSTON" not in item_name.upper():
            continue
        desc = str(meta.get("description") or "").strip()
        m = re.match(r"^Staked\s+([\d.,]+)\s+STON", desc, flags=re.IGNORECASE)
        if m:
            try:
                staked_ston_total += float(m.group(1).replace(",", ""))
                staked_positions += 1
            except ValueError:
                continue

    if staked_ston_total > 0:
        if ston_price_usd <= 0:
            ston_price_usd = await prices.get_historical_token_usd(
                session, "STON", _date_str(int(datetime.datetime.now(datetime.timezone.utc).timestamp()))
            )
        holdings.append(
            {
                "chain": "ton",
                "symbol": "STON (استیک)",
                "name": f"STON استیک‌شده در STON.fi ({staked_positions} موقعیت)",
                "amount": staked_ston_total,
                "price_usd": ston_price_usd,
                "value_usd": staked_ston_total * ston_price_usd,
                "staked": True,
            }
        )

    holdings.sort(key=lambda x: x["value_usd"], reverse=True)
    total_usd = sum(h["value_usd"] for h in holdings)
    return {
        "chain": "ton",
        "address": config.TON_ADDRESS,
        "raw_address": wallet_raw,
        "total_usd": total_usd,
        "holdings": holdings,
    }


async def sync_ton_open_lots(
    session: aiohttp.ClientSession, ton_holdings: dict[str, Any]
) -> int:
    """Compute exact FIFO open lots ONLY for currently held TON wallet assets (STON, GEMSTON, TON)."""
    wallet_raw = ton_holdings.get("raw_address", "")
    if not wallet_raw:
        acc = await _ton_get(session, f"/accounts/{config.TON_ADDRESS}")
        wallet_raw = (acc or {}).get("address", "")
    if not wallet_raw:
        return 0

    all_events: list[dict[str, Any]] = []
    before_lt: Optional[int] = None
    for _ in range(8):
        path = f"/accounts/{config.TON_ADDRESS}/events?limit=100"
        if before_lt:
            path += f"&before_lt={before_lt}"
        data = await _ton_get(session, path)
        evs = (data or {}).get("events", [])
        if not evs:
            break
        all_events.extend(evs)
        before_lt = data.get("next_from")
        if not before_lt:
            break
        await asyncio.sleep(0.25)

    if not all_events:
        return 0

    newest_lt = str(max(int(e.get("lt") or 0) for e in all_events))
    prev_lt = await db.get_sync_state("ton_open_lt")
    if prev_lt == newest_lt:
        existing = await db.get_all_tx_events("ton")
        if existing:
            return 0

    # Replay chronologically to get exact FIFO open lots for STON (liquid + staked combined)
    ston_lots: list[dict[str, Any]] = []
    latest_ton_dep: Optional[tuple[int, str, float]] = None

    for ev in reversed(all_events):
        if ev.get("is_scam"):
            continue
        ts = int(ev.get("timestamp") or 0)
        if not ts:
            continue
        d_str = _date_str(ts)
        ev_id = str(ev.get("event_id") or ev.get("lt"))

        for a in ev.get("actions") or []:
            if a.get("status") != "ok":
                continue
            atype = a.get("type")
            if atype == "JettonSwap":
                sw = a.get("JettonSwap") or {}
                j_in = (sw.get("jetton_master_in") or {}).get("symbol", "TON")
                j_out = (sw.get("jetton_master_out") or {}).get("symbol", "TON")
                dec_in = int((sw.get("jetton_master_in") or {}).get("decimals", 9))
                dec_out = int((sw.get("jetton_master_out") or {}).get("decimals", 9))
                amt_in = int(sw.get("amount_in") or sw.get("ton_in") or 0) / (10**dec_in)
                amt_out = int(sw.get("amount_out") or sw.get("ton_out") or 0) / (10**dec_out)

                if j_out == "STON" and amt_out > 0:
                    irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0
                    in_price = await prices.get_historical_token_usd(session, j_in, d_str)
                    usd_val = amt_in * in_price
                    unit_usd = usd_val / amt_out if amt_out > 0 else 0.0
                    ston_lots.append(
                        {
                            "chain": "ton",
                            "tx_hash": ev_id,
                            "timestamp": ts,
                            "date_str": d_str,
                            "direction": "deposit",
                            "asset": "STON",
                            "amount": amt_out,
                            "usd_price": unit_usd,
                            "usd_value": usd_val,
                            "irt_rate": irt_r,
                            "irt_value": usd_val * irt_r,
                            "note": f"خرید STON با {amt_in:.2f} {j_in}",
                        }
                    )
                elif j_in == "STON" and amt_in > 0:
                    _fifo_consume(ston_lots, amt_in)

            elif atype == "TonTransfer":
                info = a.get("TonTransfer") or {}
                recip = info.get("recipient") or {}
                amt = int(info.get("amount") or 0) / 1e9
                if recip.get("address") == wallet_raw and amt >= 1.0:
                    latest_ton_dep = (ts, d_str, amt)

    open_events: list[dict[str, Any]] = []
    # Keep open STON lots matching total held STON (liquid + staked)
    held_ston = sum(
        float(h["amount"])
        for h in ton_holdings.get("holdings", [])
        if h["symbol"].startswith("STON")
    )
    if held_ston > 0 and ston_lots:
        lot_sum = sum(l["amount"] for l in ston_lots)
        if lot_sum > 0 and abs(lot_sum - held_ston) / held_ston > 0.01:
            scale = held_ston / lot_sum
            for l in ston_lots:
                l["amount"] *= scale
                l["usd_value"] *= scale
                l["irt_value"] *= scale
        open_events.extend(ston_lots)

    # Remaining liquid TON in wallet
    for h in ton_holdings.get("holdings", []):
        if h["symbol"] == "TON" and float(h["amount"]) > 0:
            amt = float(h["amount"])
            ts, d_str = (
                (latest_ton_dep[0], latest_ton_dep[1])
                if latest_ton_dep
                else (
                    int(datetime.datetime.now(datetime.timezone.utc).timestamp()),
                    _date_str(int(datetime.datetime.now(datetime.timezone.utc).timestamp())),
                )
            )
            p_usd = await prices.get_historical_token_usd(session, "TON", d_str) or h["price_usd"]
            irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0
            u_val = amt * p_usd
            open_events.append(
                {
                    "chain": "ton",
                    "tx_hash": f"ton-rem-{d_str}",
                    "timestamp": ts,
                    "date_str": d_str,
                    "direction": "deposit",
                    "asset": "TON",
                    "amount": amt,
                    "usd_price": p_usd,
                    "usd_value": u_val,
                    "irt_rate": irt_r,
                    "irt_value": u_val * irt_r,
                    "note": "موجودی فعلی TON",
                }
            )
        elif h["symbol"] == "GEMSTON" and float(h["amount"]) > 0:
            # Earned free as STON.fi staking reward -> $0 cost basis
            ts = ston_lots[0]["timestamp"] if ston_lots else int(datetime.datetime.now(datetime.timezone.utc).timestamp())
            d_str = _date_str(ts)
            irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0
            open_events.append(
                {
                    "chain": "ton",
                    "tx_hash": "ton-gemston-reward",
                    "timestamp": ts,
                    "date_str": d_str,
                    "direction": "deposit",
                    "asset": "GEMSTON",
                    "amount": float(h["amount"]),
                    "usd_price": 0.0,
                    "usd_value": 0.0,
                    "irt_rate": irt_r,
                    "irt_value": 0.0,
                    "note": "پاداش استیک STON.fi (هزینه صفر)",
                }
            )

    await db.clear_tx_events_for_chain("ton")
    inserted = await db.insert_tx_events(open_events)
    await db.set_sync_state("ton_open_lt", newest_lt)
    logger.info("TON open lots synced: %d active lots (STON=%.4f)", inserted, held_ston)
    return inserted


# ==========================
# 3. BITTENSOR (TAO Open Positions)
# ==========================
def _tao_pubkey() -> bytes:
    return _b58decode(config.TAO_ADDRESS)[1:33]


def _tao_acct_key() -> str:
    pub = _tao_pubkey()
    b2 = hashlib.blake2b(pub, digest_size=16).digest()
    return TAO_SYSTEM_ACCOUNT_PREFIX + b2.hex() + pub.hex()


async def fetch_tao_holdings(
    session: aiohttp.ClientSession, tao_usd: float
) -> dict[str, Any]:
    pub = _tao_pubkey()
    acct_key = _tao_acct_key()
    raw_acct = await _rpc_call(session, config.TAO_FINNEY_RPC, "state_getStorage", [acct_key])
    free_tao = 0.0
    if raw_acct and isinstance(raw_acct, str) and len(raw_acct) >= 66:
        d = bytes.fromhex(raw_acct[2:])
        free_tao = int.from_bytes(d[16:32], "little") / 1e9

    stake_hex = await _rpc_call(
        session,
        config.TAO_FINNEY_RPC,
        "state_call",
        ["StakeInfoRuntimeApi_get_stake_info_for_coldkey", "0x" + pub.hex()],
    )
    stakes = _decode_stake_info(stake_hex)

    holdings: list[dict[str, Any]] = []
    if free_tao * tao_usd >= MIN_HOLDING_USD:
        holdings.append(
            {
                "chain": "bittensor",
                "symbol": "TAO",
                "name": "Bittensor (آزاد)",
                "amount": free_tao,
                "price_usd": tao_usd,
                "value_usd": free_tao * tao_usd,
                "staked": False,
            }
        )

    for st in stakes:
        if st["stake_rao"] <= 0:
            continue
        netuid = int(st["netuid"])
        alpha_rao = int(st["stake_rao"])
        sim_param = "0x" + netuid.to_bytes(2, "little").hex() + alpha_rao.to_bytes(8, "little").hex()
        sim_res = await _rpc_call(
            session,
            config.TAO_FINNEY_RPC,
            "state_call",
            ["SwapRuntimeApi_sim_swap_alpha_for_tao", sim_param],
        )
        tao_equiv = 0.0
        if sim_res and isinstance(sim_res, str) and len(sim_res) >= 18:
            tao_equiv = int.from_bytes(bytes.fromhex(sim_res[2:18]), "little") / 1e9
        else:
            p_param = "0x" + netuid.to_bytes(2, "little").hex()
            p_res = await _rpc_call(
                session,
                config.TAO_FINNEY_RPC,
                "state_call",
                ["SwapRuntimeApi_current_alpha_price", p_param],
            )
            if p_res and isinstance(p_res, str) and len(p_res) >= 18:
                alpha_price = int.from_bytes(bytes.fromhex(p_res[2:18]), "little") / 1e9
                tao_equiv = st["stake_alpha"] * alpha_price

        if tao_equiv * tao_usd >= MIN_HOLDING_USD:
            holdings.append(
                {
                    "chain": "bittensor",
                    "symbol": f"SN{netuid} Alpha",
                    "name": f"استیک ساب‌نت {netuid} ({st['stake_alpha']:.4f} Alpha ≈ {tao_equiv:.4f} TAO)",
                    "amount": tao_equiv,
                    "alpha_amount": st["stake_alpha"],
                    "price_usd": tao_usd,
                    "value_usd": tao_equiv * tao_usd,
                    "staked": True,
                }
            )

    holdings.sort(key=lambda x: x["value_usd"], reverse=True)
    total_usd = sum(h["value_usd"] for h in holdings)
    return {
        "chain": "bittensor",
        "address": config.TAO_ADDRESS,
        "total_usd": total_usd,
        "holdings": holdings,
    }


async def sync_tao_open_lots(
    session: aiohttp.ClientSession, _tao_holdings: dict[str, Any]
) -> int:
    """Incrementally scan Bittensor archive for TAO deposits/withdrawals and maintain FIFO open lots."""
    pub = _tao_pubkey()
    acct_key = _tao_acct_key()
    head_hdr = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "chain_getHeader", [])
    if not head_hdr or "number" not in head_hdr:
        return 0
    head = int(head_hdr["number"], 16)
    last_blk_str = await db.get_sync_state("tao_last_block")
    start_blk = max(1, int(last_blk_str)) if last_blk_str else 1
    if start_blk >= head:
        return 0

    async def get_acct(blk: int) -> Optional[tuple[int, int]]:
        bh = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "chain_getBlockHash", [blk])
        if not bh:
            return None
        res = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "state_getStorage", [acct_key, bh])
        if not res:
            return None
        d = bytes.fromhex(res[2:])
        return (int.from_bytes(d[0:4], "little"), int.from_bytes(d[16:32], "little"))

    async def get_ts(blk: int) -> int:
        bh = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "chain_getBlockHash", [blk])
        res = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "state_getStorage", [TAO_TIMESTAMP_KEY, bh])
        if not res:
            return int(datetime.datetime.now(datetime.timezone.utc).timestamp())
        return int(int.from_bytes(bytes.fromhex(res[2:]), "little") / 1000)

    async def get_total_stake_rao(blk: int) -> Optional[int]:
        bh = await _rpc_call(session, config.TAO_ARCHIVE_RPC, "chain_getBlockHash", [blk])
        if not bh:
            return None
        res = await _rpc_call(
            session,
            config.TAO_ARCHIVE_RPC,
            "state_call",
            ["StakeInfoRuntimeApi_get_stake_info_for_coldkey", "0x" + pub.hex(), bh],
        )
        if res is None:
            return None
        return sum(s["stake_rao"] for s in _decode_stake_info(res))

    changes: list[tuple[int, Optional[tuple[int, int]], Optional[tuple[int, int]]]] = []

    async def find_changes(
        lo: int,
        hi: int,
        s_lo: Optional[tuple[int, int]],
        s_hi: Optional[tuple[int, int]],
    ) -> None:
        if s_lo == s_hi or lo >= hi:
            return
        if hi - lo == 1:
            changes.append((hi, s_lo, s_hi))
            return
        mid = (lo + hi) // 2
        s_mid = await get_acct(mid)
        await find_changes(lo, mid, s_lo, s_mid)
        await find_changes(mid, hi, s_mid, s_hi)

    s_start = await get_acct(start_blk)
    s_head = await get_acct(head)
    await find_changes(start_blk, head, s_start, s_head)

    existing = await db.get_all_tx_events("bittensor")
    open_lots: list[dict[str, Any]] = [
        {
            "chain": t["chain"],
            "tx_hash": t["tx_hash"],
            "timestamp": t["timestamp"],
            "date_str": t["date_str"],
            "direction": "deposit",
            "asset": t["asset"],
            "amount": t["amount"],
            "usd_price": t["usd_price"],
            "usd_value": t["usd_value"],
            "irt_rate": t["irt_rate"],
            "irt_value": t["irt_value"],
            "note": t["note"],
        }
        for t in existing
        if t["direction"] == "deposit"
    ]
    seen_hashes = {l["tx_hash"] for l in open_lots}
    held_tao_total = sum(float(h["amount"]) for h in _tao_holdings.get("holdings", []))

    for blk, prev, curr in changes:
        p_n, p_f = (prev[0], prev[1]) if prev else (0, 0)
        c_n, c_f = (curr[0], curr[1]) if curr else (0, 0)
        delta_tao = (c_f - p_f) / 1e9
        ts = await get_ts(blk)
        d_str = _date_str(ts)
        irt_r = await db.get_price_for_date("USD_IRT", d_str) or 0.0
        usd_price = await prices.get_historical_token_usd(session, "TAO", d_str)

        if c_n == p_n and delta_tao > 0.001:
            tx_h = f"block-{blk}-dep"
            if tx_h in seen_hashes:
                continue
            usd_val = delta_tao * usd_price
            open_lots.append(
                {
                    "chain": "bittensor",
                    "tx_hash": tx_h,
                    "timestamp": ts,
                    "date_str": d_str,
                    "direction": "deposit",
                    "asset": "TAO",
                    "amount": delta_tao,
                    "usd_price": usd_price,
                    "usd_value": usd_val,
                    "irt_rate": irt_r,
                    "irt_value": usd_val * irt_r,
                    "note": f"خرید/واریز TAO (بلاک {blk})",
                }
            )
            seen_hashes.add(tx_h)
        elif c_n > p_n and delta_tao < -0.001:
            prev_stake = await get_total_stake_rao(blk - 1)
            curr_stake = await get_total_stake_rao(blk)
            # If stake increased, or RPC couldn't prove withdrawal, or current total TAO still accounts for all open lots -> internal staking!
            if prev_stake is None or curr_stake is None or curr_stake > prev_stake:
                continue
            lot_sum = sum(l["amount"] for l in open_lots)
            if held_tao_total >= lot_sum * 0.92:
                continue
            _fifo_consume(open_lots, abs(delta_tao))

    if changes:
        await db.clear_tx_events_for_chain("bittensor")
        await db.insert_tx_events(open_lots)
    await db.set_sync_state("tao_last_block", str(head))
    logger.info("Bittensor open lots synced: %d active lots", len(open_lots))
    return len(open_lots)
