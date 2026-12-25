import datetime
import logging
from typing import Any

import aiohttp
import jdatetime

import db
import prices
import wallets

logger = logging.getLogger(__name__)


def to_jalali(date_str: str) -> str:
    try:
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
        jd = jdatetime.date.fromgregorian(date=dt)
        return jd.strftime("%Y/%m/%d")
    except Exception:
        return date_str


async def sync_all_data(force_resync_history: bool = False) -> dict[str, Any]:
    """Refresh prices, sync open-position buy lots ONLY for currently held assets, compute PnL & save snapshot."""
    async with aiohttp.ClientSession() as session:
        await prices.sync_historical_usd_irt(session)
        await prices.sync_historical_crypto_prices(session)

        # Fetch live prices & current holdings FIRST so we only trace assets currently in wallets
        usd_irt = await prices.fetch_live_usd_irt(session)
        live_crypto = await prices.fetch_live_crypto_usd(session)

        sol_w = await wallets.fetch_solana_holdings(session, live_crypto.get("SOL", 0.0))
        ton_w = await wallets.fetch_ton_holdings(session, live_crypto.get("TON", 0.0))
        tao_w = await wallets.fetch_tao_holdings(session, live_crypto.get("TAO", 0.0))

        # Keep today's live USD prices of primary held assets updated in price_cache
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        for w_obj in (sol_w, ton_w, tao_w):
            for h in w_obj.get("holdings", []):
                sym = h["symbol"].split(" ")[0].upper()
                if sym in ("USELESS", "POPCAT", "STON", "SOL", "TON", "TAO") and h["price_usd"] > 0:
                    await db.upsert_prices(f"USD_{sym}", [(today, float(h["price_usd"]))])

        if force_resync_history:
            await db.set_sync_state("sol_open_sig", "")
            await db.set_sync_state("ton_open_lt", "")
            await db.set_sync_state("tao_last_block", "1")
            for chain in ("solana", "ton", "bittensor"):
                await db.clear_tx_events_for_chain(chain)

        # Sync FIFO open buy lots ONLY for currently held assets
        await wallets.sync_solana_open_lots(session, sol_w)
        await wallets.sync_ton_open_lots(session, ton_w)
        await wallets.sync_tao_open_lots(session, tao_w)

    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_ts = int(now_dt.timestamp())
    today = now_dt.strftime("%Y-%m-%d")

    txs = await db.get_all_tx_events()
    chain_map = {"solana": sol_w, "ton": ton_w, "bittensor": tao_w}
    wallets_out: dict[str, Any] = {}

    tot_current_usd = 0.0
    tot_cost_usd = 0.0
    tot_cost_irt = 0.0

    for chain, w_data in chain_map.items():
        c_lots = [t for t in txs if t["chain"] == chain and t["direction"] == "deposit"]
        cost_usd = sum(float(t["usd_value"]) for t in c_lots)
        cost_irt = sum(float(t["irt_value"]) for t in c_lots)
        avg_buy_irt_rate = (cost_irt / cost_usd) if cost_usd > 0 else usd_irt

        cur_usd = float(w_data["total_usd"])
        cur_irt = cur_usd * usd_irt
        pnl_usd = cur_usd - cost_usd
        pnl_irt = cur_irt - cost_irt
        pnl_usd_pct = (pnl_usd / cost_usd * 100.0) if cost_usd > 0 else 0.0
        pnl_irt_pct = (pnl_irt / cost_irt * 100.0) if cost_irt > 0 else 0.0

        # Enrich each holding with Toman value & per-asset open cost basis
        holdings_enriched = []
        for h in w_data["holdings"]:
            he = dict(h)
            he["value_irt"] = he["value_usd"] * usd_irt
            holdings_enriched.append(he)

        wallets_out[chain] = {
            "chain": chain,
            "address": w_data["address"],
            "current_usd": round(cur_usd, 2),
            "current_irt": round(cur_irt),
            "cost_usd": round(cost_usd, 2),
            "cost_irt": round(cost_irt),
            "net_invested_usd": round(cost_usd, 2),
            "net_invested_irt": round(cost_irt),
            "avg_buy_irt_rate": round(avg_buy_irt_rate),
            "pnl_usd": round(pnl_usd, 2),
            "pnl_usd_pct": round(pnl_usd_pct, 2),
            "pnl_irt": round(pnl_irt),
            "pnl_irt_pct": round(pnl_irt_pct, 2),
            "holdings": holdings_enriched,
            "tx_count": len(c_lots),
        }

        tot_current_usd += cur_usd
        tot_cost_usd += cost_usd
        tot_cost_irt += cost_irt

    tot_current_irt = tot_current_usd * usd_irt
    tot_pnl_usd = tot_current_usd - tot_cost_usd
    tot_pnl_irt = tot_current_irt - tot_cost_irt

    await db.save_snapshot(
        timestamp=now_ts,
        date_str=today,
        usd_irt_rate=usd_irt,
        total_usd=tot_current_usd,
        total_irt=tot_current_irt,
        cost_usd=tot_cost_usd,
        cost_irt=tot_cost_irt,
        pnl_usd=tot_pnl_usd,
        pnl_irt=tot_pnl_irt,
        breakdown=wallets_out,
    )

    return await build_dashboard_payload()


def _nearest_price(series: dict[str, float], date_str: str) -> float:
    if not series:
        return 0.0
    if date_str in series:
        return series[date_str]
    keys = [k for k in series.keys() if k <= date_str]
    if keys:
        return series[keys[-1]]
    return series[next(iter(series.keys()))]


async def build_dashboard_payload() -> dict[str, Any]:
    """Assemble KPI, open-position wallet breakdown, per-asset TradingView charts, and open buy lots."""
    snaps = await db.get_snapshots()
    if not snaps:
        return {"ready": False}
    latest = snaps[-1]
    breakdown: dict[str, Any] = latest["breakdown"]
    usd_irt = float(latest["usd_irt_rate"])

    # Weekly change (compare against closest snapshot ~7 days ago)
    target_ts = latest["timestamp"] - 7 * 86400
    older_snaps = [s for s in snaps[:-1] if s["timestamp"] <= target_ts + 86400]
    if older_snaps:
        ref = min(older_snaps, key=lambda s: abs(s["timestamp"] - target_ts))
        weekly_label = "۷ روز گذشته"
    elif len(snaps) >= 2:
        ref = snaps[0]
        days = max(1, round((latest["timestamp"] - ref["timestamp"]) / 86400))
        weekly_label = f"{days} روز اخیر"
    else:
        ref = None
        weekly_label = "از امروز ثبت می‌شود"

    weekly_change_usd = (latest["total_usd"] - ref["total_usd"]) if ref else 0.0
    weekly_change_irt = (latest["total_irt"] - ref["total_irt"]) if ref else 0.0
    weekly_change_usd_pct = (
        (weekly_change_usd / ref["total_usd"] * 100.0) if (ref and ref["total_usd"] > 0) else 0.0
    )
    weekly_change_irt_pct = (
        (weekly_change_irt / ref["total_irt"] * 100.0) if (ref and ref["total_irt"] > 0) else 0.0
    )

    txs = [t for t in await db.get_all_tx_events() if t["direction"] == "deposit"]
    txs_out = []
    for t in reversed(txs):
        txs_out.append(
            {
                "chain": t["chain"],
                "tx_hash": t["tx_hash"],
                "date_str": t["date_str"],
                "jalali_date": to_jalali(t["date_str"]),
                "direction": t["direction"],
                "asset": t["asset"],
                "amount": round(t["amount"], 6),
                "usd_price": round(t["usd_price"], 6),
                "usd_value": round(t["usd_value"], 2),
                "irt_rate": round(t["irt_rate"]),
                "irt_value": round(t["irt_value"]),
                "note": t["note"],
            }
        )

    irt_series = await db.get_price_series("USD_IRT")
    price_series_map = {
        "USELESS": await db.get_price_series("USD_USELESS"),
        "POPCAT": await db.get_price_series("USD_POPCAT"),
        "STON": await db.get_price_series("USD_STON"),
        "TAO": await db.get_price_series("USD_TAO"),
        "SOL": await db.get_price_series("USD_SOL"),
        "TON": await db.get_price_series("USD_TON"),
    }

    def build_portfolio_all_chart() -> dict[str, Any]:
        # Start chart shortly before earliest meaningful open buy lot (>= $10) so chart stays focused
        major_dates = sorted(t["date_str"] for t in txs if float(t["usd_value"]) >= 10.0)
        today_d = datetime.datetime.strptime(latest["date_str"], "%Y-%m-%d").date()
        if major_dates:
            first_d = datetime.datetime.strptime(major_dates[0], "%Y-%m-%d").date()
            start_d = min(first_d - datetime.timedelta(days=10), today_d - datetime.timedelta(days=90))
        else:
            start_d = today_d - datetime.timedelta(days=120)

        # Build continuous daily timeline from start_d to today_d
        all_dates: list[str] = []
        cur = start_d
        while cur <= today_d:
            all_dates.append(cur.strftime("%Y-%m-%d"))
            cur += datetime.timedelta(days=1)

        # Pre-sort lots chronologically
        sorted_lots = sorted(txs, key=lambda t: t["date_str"])
        points = []
        for d in all_dates:
            r_irt = _nearest_price(irt_series, d) or usd_irt
            cum_cost_usd = 0.0
            cum_cost_irt = 0.0
            val_usd = 0.0
            for t in sorted_lots:
                if t["date_str"] > d:
                    continue
                cum_cost_usd += float(t["usd_value"])
                cum_cost_irt += float(t["irt_value"])
                sym = t["asset"].upper()
                amt = float(t["amount"])
                if sym in ("USDC", "USDT", "USD₮"):
                    val_usd += amt
                elif sym in price_series_map and price_series_map[sym]:
                    val_usd += amt * _nearest_price(price_series_map[sym], d)

            # Anchor final day exactly to live snapshot total (includes staking rewards & live alpha rates)
            if d == latest["date_str"]:
                val_usd = float(latest["total_usd"])
                val_irt = float(latest["total_irt"])
            else:
                val_irt = val_usd * r_irt

            points.append(
                {
                    "time": d,
                    "jalali": to_jalali(d),
                    "usd": round(val_usd, 2),
                    "irt": round(val_irt),
                    "cost_usd": round(cum_cost_usd, 2),
                    "cost_irt": round(cum_cost_irt),
                    "usd_irt": round(r_irt),
                }
            )

        # Group meaningful entries (>= $5) by date for clean portfolio entry markers
        grouped: dict[str, dict[str, Any]] = {}
        for t in sorted_lots:
            if float(t["usd_value"]) < 5.0:
                continue
            d_key = t["date_str"]
            if d_key < all_dates[0]:
                continue
            if d_key not in grouped:
                grouped[d_key] = {
                    "time": d_key,
                    "jalali": to_jalali(d_key),
                    "direction": "deposit",
                    "assets": [],
                    "usd_value": 0.0,
                    "irt_value": 0.0,
                    "irt_rate": round(float(t["irt_rate"])),
                }
            g = grouped[d_key]
            sym = t["asset"].upper()
            if sym not in g["assets"]:
                g["assets"].append(sym)
            g["usd_value"] += float(t["usd_value"])
            g["irt_value"] += float(t["irt_value"])

        markers = []
        for d_key in sorted(grouped.keys()):
            g = grouped[d_key]
            markers.append(
                {
                    "time": g["time"],
                    "jalali": g["jalali"],
                    "direction": "deposit",
                    "asset": " + ".join(g["assets"]),
                    "amount": 0,
                    "usd_value": round(g["usd_value"], 2),
                    "irt_value": round(g["irt_value"]),
                    "unit_usd": round(g["usd_value"], 2),
                    "unit_irt": round(g["irt_value"]),
                    "irt_rate": g["irt_rate"],
                }
            )

        tot_c_usd = sum(float(w.get("cost_usd", 0.0)) for w in breakdown.values())
        tot_c_irt = sum(float(w.get("cost_irt", 0.0)) for w in breakdown.values())

        return {
            "chain": "all",
            "symbol": "کل سبد",
            "title": "ارزش کل سبد دارایی‌ها",
            "subtitle": "مجموع ارزش فعلی هر ۳ کیف پول (Solana + TON + Bittensor)",
            "is_portfolio": True,
            "held_amount": 3,
            "current_price_usd": round(latest["total_usd"], 2),
            "current_price_irt": round(latest["total_irt"]),
            "avg_entry_usd": round(tot_c_usd, 2),
            "avg_entry_irt": round(tot_c_irt),
            "entry_count": len(markers),
            "points": points,
            "markers": markers,
        }

    def build_asset_chart(chain: str, sym: str, title: str, subtitle: str) -> dict[str, Any]:
        p_series = price_series_map.get(sym, {})
        c_lots = [t for t in txs if t["chain"] == chain and t["asset"].upper() == sym]

        today_d = datetime.datetime.strptime(latest["date_str"], "%Y-%m-%d").date()
        if c_lots:
            first_tx_d = datetime.datetime.strptime(c_lots[0]["date_str"], "%Y-%m-%d").date()
            start_d = min(first_tx_d - datetime.timedelta(days=30), today_d - datetime.timedelta(days=120))
        else:
            start_d = today_d - datetime.timedelta(days=180)
        start_str = start_d.strftime("%Y-%m-%d")

        valid_dates = sorted(d for d in p_series.keys() if start_str <= d <= latest["date_str"])
        if latest["date_str"] not in valid_dates and p_series:
            valid_dates.append(latest["date_str"])

        points = []
        for d in valid_dates:
            p_usd = p_series.get(d) or _nearest_price(p_series, d)
            r_irt = _nearest_price(irt_series, d) or usd_irt
            if p_usd <= 0:
                continue
            points.append(
                {
                    "time": d,
                    "jalali": to_jalali(d),
                    "usd": round(p_usd, 6),
                    "irt": round(p_usd * r_irt),
                    "usd_irt": round(r_irt),
                }
            )

        grouped: dict[str, dict[str, Any]] = {}
        qty_sum = 0.0
        usd_sum = 0.0
        irt_sum = 0.0
        for t in c_lots:
            qty_sum += float(t["amount"])
            usd_sum += float(t["usd_value"])
            irt_sum += float(t["irt_value"])
            d_key = t["date_str"]
            if d_key not in grouped:
                grouped[d_key] = {
                    "time": d_key,
                    "jalali": to_jalali(d_key),
                    "direction": "deposit",
                    "asset": sym,
                    "amount": 0.0,
                    "usd_value": 0.0,
                    "irt_value": 0.0,
                    "unit_usd": float(t["usd_price"]),
                    "unit_irt": round(float(t["usd_price"]) * float(t["irt_rate"])),
                    "irt_rate": round(float(t["irt_rate"])),
                    "count": 0,
                }
            g = grouped[d_key]
            g["amount"] += float(t["amount"])
            g["usd_value"] += float(t["usd_value"])
            g["irt_value"] += float(t["irt_value"])
            g["count"] += 1

        markers = []
        for d_key in sorted(grouped.keys()):
            g = grouped[d_key]
            g["amount"] = round(g["amount"], 6)
            g["usd_value"] = round(g["usd_value"], 2)
            g["irt_value"] = round(g["irt_value"])
            if g["amount"] > 0:
                g["unit_usd"] = round(g["usd_value"] / g["amount"], 6)
                g["unit_irt"] = round(g["irt_value"] / g["amount"])
            markers.append(g)

        cur_usd = points[-1]["usd"] if points else 0.0
        cur_irt = points[-1]["irt"] if points else 0
        avg_usd = round(usd_sum / qty_sum, 6) if qty_sum > 0 else 0.0
        avg_irt = round(irt_sum / qty_sum) if qty_sum > 0 else 0

        return {
            "chain": chain,
            "symbol": sym,
            "title": title,
            "subtitle": subtitle,
            "is_portfolio": False,
            "held_amount": round(qty_sum, 4),
            "current_price_usd": cur_usd,
            "current_price_irt": cur_irt,
            "avg_entry_usd": avg_usd,
            "avg_entry_irt": avg_irt,
            "entry_count": len(markers),
            "points": points,
            "markers": markers,
        }

    tot_cost_usd = sum(float(w.get("cost_usd", w.get("net_invested_usd", 0.0))) for w in breakdown.values())
    tot_cost_irt = sum(float(w.get("cost_irt", w.get("net_invested_irt", 0.0))) for w in breakdown.values())
    tot_pnl_usd = latest["total_usd"] - tot_cost_usd
    tot_pnl_irt = latest["total_irt"] - tot_cost_irt
    tot_avg_buy_irt_rate = round(tot_cost_irt / tot_cost_usd) if tot_cost_usd > 0 else round(usd_irt)

    return {
        "ready": True,
        "updated_at": latest["timestamp"],
        "updated_jalali": to_jalali(latest["date_str"]),
        "usd_irt_rate": round(usd_irt),
        "totals": {
            "current_usd": round(latest["total_usd"], 2),
            "current_irt": round(latest["total_irt"]),
            "cost_usd": round(tot_cost_usd, 2),
            "cost_irt": round(tot_cost_irt),
            "net_invested_usd": round(tot_cost_usd, 2),
            "net_invested_irt": round(tot_cost_irt),
            "avg_buy_irt_rate": tot_avg_buy_irt_rate,
            "pnl_usd": round(tot_pnl_usd, 2),
            "pnl_usd_pct": round((tot_pnl_usd / tot_cost_usd * 100.0) if tot_cost_usd > 0 else 0.0, 2),
            "pnl_irt": round(tot_pnl_irt),
            "pnl_irt_pct": round((tot_pnl_irt / tot_cost_irt * 100.0) if tot_cost_irt > 0 else 0.0, 2),
            "weekly_label": weekly_label,
            "weekly_change_usd": round(weekly_change_usd, 2),
            "weekly_change_usd_pct": round(weekly_change_usd_pct, 2),
            "weekly_change_irt": round(weekly_change_irt),
            "weekly_change_irt_pct": round(weekly_change_irt_pct, 2),
        },
        "wallets": breakdown,
        "asset_charts": {
            "all": build_portfolio_all_chart(),
            "solana": build_asset_chart("solana", "USELESS", "USELESS · Solana", "دارایی اصلی کیف پول سولانا"),
            "ton": build_asset_chart("ton", "STON", "STON · TON", "استیک‌شده در STON.fi + موجودی آزاد"),
            "bittensor": build_asset_chart("bittensor", "TAO", "TAO · Bittensor", "استیک ساب‌نت ۵۱ و ۵۳ + موجودی آزاد"),
        },
        "transactions": txs_out,
        "snapshot_count": len(snaps),
    }
