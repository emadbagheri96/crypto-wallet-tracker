import datetime
import functools
import logging
from typing import Any
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update, WebAppInfo
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

import config
import db
import portfolio

logger = logging.getLogger(__name__)

CHAIN_TITLES = {
    "solana": "🟣 Solana",
    "ton": "🔵 TON",
    "bittensor": "⚪ Bittensor (TAO)",
}

FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa_num(s: object) -> str:
    return str(s).translate(FA_DIGITS)


def fmt_usd(val: float, signed: bool = False) -> str:
    prefix = "-$" if val < 0 else ("+$" if signed and val > 0 else "$")
    return f"{prefix}{abs(val):,.2f}"


def fmt_irt(val: float, signed: bool = False) -> str:
    rounded = int(round(val))
    sign = "−" if rounded < 0 else ("+" if signed and rounded > 0 else "")
    return f"{sign}{fa_num(f'{abs(rounded):,}')} تومان"


def fmt_irt_short(val: float, signed: bool = False) -> str:
    n = float(val)
    sign = "−" if n < 0 else ("+" if signed and n > 0 else "")
    a = abs(n)
    if a >= 1_000_000:
        return f"{sign}{fa_num(f'{a / 1_000_000:,.2f}')} میلیون تومان"
    if a >= 1_000:
        return f"{sign}{fa_num(f'{int(round(a / 1_000)):,}')} هزار تومان"
    return f"{sign}{fa_num(int(round(a)))} تومان"


def fmt_pct(val: float) -> str:
    sign = "+" if val > 0 else ("−" if val < 0 else "")
    return f"{sign}{fa_num(f'{abs(val):.1f}')}٪"


def owner_only(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if not user or user.id != config.ALLOWED_USER_ID:
            return
        return await func(update, context, *args, **kwargs)

    return wrapper


def main_keyboard() -> InlineKeyboardMarkup:
    """Single-click direct Telegram Mini App button + refresh and entry history buttons."""
    if config.REQUIRE_TG_WEBAPP_INITDATA:
        import time as _time
        chart_btn = InlineKeyboardButton(
            "📈 مشاهده نمودار قیمت و نقاط ورود",
            web_app=WebAppInfo(url=f"{config.APP_PUBLIC_URL}/chart?v={int(_time.time())}"),
        )
    else:
        chart_btn = InlineKeyboardButton(
            "📈 مشاهده نمودار قیمت و نقاط ورود",
            callback_data="open_chart_fallback",
        )

    return InlineKeyboardMarkup(
        [
            [chart_btn],
            [
                InlineKeyboardButton("🔄 بروزرسانی لحظه‌ای", callback_data="refresh_report"),
                InlineKeyboardButton("🧾 نقاط ورود فعلی", callback_data="show_txs"),
            ],
        ]
    )


def format_report_text(data: dict[str, Any], header: str = "📊 گزارش دارایی‌های فعلی") -> str:
    if not data.get("ready"):
        return "هنوز گزارشی ثبت نشده است. دکمه «بروزرسانی لحظه‌ای» را بزنید."

    t = data["totals"]
    usd_icon = "🟢" if t["pnl_usd"] >= 0 else "🔴"
    irt_icon = "🟢" if t["pnl_irt"] >= 0 else "🔴"
    rate_now = fa_num(f"{data['usd_irt_rate']:,}")
    rate_avg = fa_num(f"{t.get('avg_buy_irt_rate', data['usd_irt_rate']):,}")

    lines = [
        f"<b>{header}</b>",
        f"🗓 {fa_num(data['updated_jalali'])}  |  💵 تتر: <b>{rate_now}</b> تومان",
        "",
        "<blockquote>"
        "<b>💎 جمع کل دارایی‌های فعلی (۳ کیف پول)</b>\n"
        f"• ارزش امروز: <b><code>{fmt_usd(t['current_usd'])}</code></b>  ({fmt_irt_short(t['current_irt'])})\n"
        f"• قیمت خرید: <code>{fmt_usd(t['cost_usd'])}</code>  ({fmt_irt_short(t['cost_irt'])})\n"
        f"• میانگین دلار خرید: {rate_avg} تومان\n"
        "─────────────\n"
        f"{usd_icon} سود/زیان دلاری: <b><code>{fmt_usd(t['pnl_usd'], True)}</code></b> ({fmt_pct(t['pnl_usd_pct'])})\n"
        f"{irt_icon} سود/زیان تومنی: <b>{fmt_irt_short(t['pnl_irt'], True)}</b> ({fmt_pct(t['pnl_irt_pct'])})"
        "</blockquote>",
    ]

    if t["weekly_label"] != "از امروز ثبت می‌شود":
        w_icon = "📈" if t["weekly_change_usd"] >= 0 else "📉"
        lines.append(
            f"{w_icon} تغییر {fa_num(t['weekly_label'])}: "
            f"<code>{fmt_usd(t['weekly_change_usd'], True)}</code> | {fmt_irt_short(t['weekly_change_irt'], True)}"
        )

    lines.append("")
    for chain in ("solana", "ton", "bittensor"):
        w = data["wallets"].get(chain)
        if not w:
            continue
        u_ic = "🟢" if w["pnl_usd"] >= 0 else "🔴"
        i_ic = "🟢" if w["pnl_irt"] >= 0 else "🔴"
        w_avg = fa_num(f"{w.get('avg_buy_irt_rate', data['usd_irt_rate']):,}")

        holdings_lines = []
        for h in w.get("holdings", [])[:4]:
            tag = " 🔒" if h.get("staked") else ""
            amt_s = f"{h['amount']:,.2f}" if h["amount"] >= 10 else f"{h['amount']:.4f}"
            holdings_lines.append(
                f"   ▫ <code>{h['symbol']}</code>{tag}: {fa_num(amt_s)}  (<code>${h['value_usd']:.2f}</code>)"
            )
        holdings_block = "\n".join(holdings_lines)

        lines.append(
            f"<blockquote><b>{CHAIN_TITLES[chain]}</b>\n"
            f"ارزش امروز: <b><code>{fmt_usd(w['current_usd'])}</code></b> ({fmt_irt_short(w['current_irt'])})\n"
            f"هزینه خرید: <code>{fmt_usd(w['cost_usd'])}</code> ({fmt_irt_short(w['cost_irt'])}) · دلار خرید: {w_avg}\n"
            f"{u_ic} دلاری: <b><code>{fmt_usd(w['pnl_usd'], True)}</code></b> ({fmt_pct(w['pnl_usd_pct'])})\n"
            f"{i_ic} تومنی: <b>{fmt_irt_short(w['pnl_irt'], True)}</b> ({fmt_pct(w['pnl_irt_pct'])})\n"
            f"{holdings_block}</blockquote>"
        )

    return "\n".join(lines)


def format_txs_text(data: dict[str, Any]) -> str:
    txs = data.get("transactions", [])[:15]
    if not txs:
        return "نقطه ورودی برای دارایی‌های فعلی ثبت نشده است."
    lines = ["<b>🧾 نقاط ورود دارایی‌های فعلی در کیف پول</b>\n"]
    for tx in txs:
        unit_irt = int(round(tx["usd_price"] * tx["irt_rate"]))
        tx_rate_s = fa_num(f"{tx['irt_rate']:,}")
        lines.append(
            f"• <b>{fa_num(tx['jalali_date'])}</b> | {tx['chain'].upper()} · <code>{tx['asset']}</code>\n"
            f"  مقدار: <code>{tx['amount']:g}</code>  |  خرید: <code>{fmt_usd(tx['usd_value'])}</code> ({fmt_irt_short(tx['irt_value'])})\n"
            f"  قیمت واحد: {fmt_irt(unit_irt)} · دلار: {tx_rate_s} تومان"
        )
    if len(data.get("transactions", [])) > 15:
        extra = len(data["transactions"]) - 15
        lines.append(f"\n… و {fa_num(extra)} پله دیگر در صفحه نمودار.")
    return "\n".join(lines)


@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = await portfolio.build_dashboard_payload()
    if data.get("ready"):
        text = format_report_text(data, "📊 وضعیت دارایی‌های فعلی شما")
    else:
        text = "سلام! برای دریافت اولین گزارش، دکمه «بروزرسانی لحظه‌ای» را بزنید."
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=main_keyboard()
    )


@owner_only
async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = await portfolio.build_dashboard_payload()
    if not data.get("ready"):
        await update.effective_message.reply_text("در حال دریافت اطلاعات از شبکه…")
        data = await portfolio.sync_all_data()
    await update.effective_message.reply_text(
        format_report_text(data),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


@owner_only
async def cmd_refresh(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    wait_msg = await update.effective_message.reply_text("در حال بروزرسانی قیمت‌ها و دارایی‌های فعلی…")
    try:
        data = await portfolio.sync_all_data()
        await wait_msg.edit_text(
            format_report_text(data, "📊 گزارش لحظه‌ای دارایی‌های فعلی"),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
    except Exception as exc:
        logger.exception("Manual refresh failed")
        await wait_msg.edit_text(
            f"بروزرسانی انجام نشد. چند لحظه بعد دوباره تلاش کنید.\n({type(exc).__name__})"
        )


@owner_only
async def cmd_chart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if config.REQUIRE_TG_WEBAPP_INITDATA:
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "📈 باز کردن نمودار قیمت و نقاط ورود",
                        web_app=WebAppInfo(url=f"{config.APP_PUBLIC_URL}/chart"),
                    )
                ]
            ]
        )
        await update.effective_message.reply_text(
            "برای دیدن نمودار تومنی/دلاری و نقاط ورود، دکمه زیر را بزنید:",
            reply_markup=kb,
        )
    else:
        token = await db.create_auth_token(config.ALLOWED_USER_ID, ttl_seconds=120)
        url = f"{config.APP_PUBLIC_URL}/auth?t={token}"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📈 باز کردن نمودار", url=url)]])
        await update.effective_message.reply_text("پیوند یک‌بارمصرف نمودار:", reply_markup=kb)


@owner_only
async def cmd_txs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    data = await portfolio.build_dashboard_payload()
    await update.effective_message.reply_text(
        format_txs_text(data),
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


@owner_only
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    action = query.data

    if action == "open_chart_fallback":
        token = await db.create_auth_token(config.ALLOWED_USER_ID, ttl_seconds=120)
        url = f"{config.APP_PUBLIC_URL}/auth?t={token}"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📈 باز کردن نمودار", url=url)]])
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text="پیوند یک‌بارمصرف نمودار:", reply_markup=kb
        )
    elif action == "refresh_report":
        try:
            data = await portfolio.sync_all_data()
            await query.edit_message_text(
                format_report_text(data, "📊 گزارش لحظه‌ای دارایی‌های فعلی"),
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
        except Exception as exc:
            logger.exception("Callback refresh failed")
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"بروزرسانی انجام نشد. چند لحظه بعد دوباره تلاش کنید.\n({type(exc).__name__})",
            )
    elif action == "show_txs":
        data = await portfolio.build_dashboard_payload()
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text=format_txs_text(data),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )


async def job_weekly_report(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        data = await portfolio.sync_all_data()
        await context.bot.send_message(
            chat_id=config.ALLOWED_USER_ID,
            text=format_report_text(data, "📅 گزارش هفتگی دارایی‌های فعلی"),
            parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
        logger.info("Weekly report sent to owner")
    except Exception:
        logger.exception("Failed to send weekly report")


async def job_snapshot_collector(_context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        await portfolio.sync_all_data()
        logger.info("Periodic snapshot saved")
    except Exception:
        logger.exception("Periodic snapshot failed")


def build_application() -> Application:
    app = Application.builder().token(config.TELEGRAM_WALLET_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("chart", cmd_chart))
    app.add_handler(CommandHandler("txs", cmd_txs))
    app.add_handler(CallbackQueryHandler(on_callback))

    tz = ZoneInfo(config.TIMEZONE_NAME)
    report_time = datetime.time(
        hour=config.WEEKLY_HOUR, minute=config.WEEKLY_MINUTE, tzinfo=tz
    )
    app.job_queue.run_daily(
        job_weekly_report,
        time=report_time,
        days=(5,),
        name="weekly_friday_report",
    )
    app.job_queue.run_repeating(
        job_snapshot_collector,
        interval=config.SNAPSHOT_INTERVAL_SEC,
        first=config.SNAPSHOT_INTERVAL_SEC,
        name="periodic_snapshot",
    )
    return app
