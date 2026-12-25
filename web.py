import hashlib
import hmac
import json
import logging
import time
import urllib.parse
from typing import Optional

from aiohttp import web

import config
import db
import portfolio

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "wt_session"


def verify_tg_init_data(
    init_data: str, bot_token: str, allowed_user_id: int, max_age_sec: int = 900
) -> Optional[dict]:
    """Validate Telegram WebApp initData using official HMAC-SHA256 verification."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    except Exception:
        return None
    data: dict[str, str] = {}
    received_hash = ""
    for k, v in pairs:
        if k == "hash":
            received_hash = v
        else:
            data[k] = v
    if not received_hash or "auth_date" not in data or "user" not in data:
        return None

    data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data.keys()))
    secret_key = hmac.new(
        b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256
    ).digest()
    calc_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(calc_hash, received_hash):
        return None

    try:
        auth_date = int(data["auth_date"])
    except ValueError:
        return None
    if abs(int(time.time()) - auth_date) > max_age_sec:
        return None

    try:
        user_obj = json.loads(data["user"])
    except Exception:
        return None
    if int(user_obj.get("id", 0)) != allowed_user_id:
        return None
    return user_obj


def _forbidden_html(
    message: str = "دسترسی مجاز نیست. این صفحه فقط از طریق دکمه ربات تلگرام برای مالک باز می‌شود.",
) -> web.Response:
    html = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>دسترسی مسدود شد</title>
<style>
  :root {{ color-scheme: dark light; font-family: system-ui, -apple-system, "Vazirmatn", sans-serif; }}
  body {{ margin: 0; min-block-size: 100dvb; display: grid; place-items: center; padding: 1.5rem;
         background: Canvas; color: CanvasText; }}
  .box {{ max-inline-size: 28rem; border: 1px solid color-mix(in srgb, CanvasText 18%, transparent);
          border-radius: 1rem; padding: 2rem; text-align: center; }}
  h1 {{ margin: 0 0 0.75rem; font-size: 1.25rem; }}
  p {{ margin: 0; line-height: 1.7; opacity: 0.85; }}
</style>
</head>
<body>
  <main class="box">
    <h1>دسترسی مسدود شد</h1>
    <p>{message}</p>
  </main>
</body>
</html>"""
    return web.Response(
        text=html,
        status=403,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
        },
    )


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def handle_auth(request: web.Request) -> web.Response:
    """Single-use token exchange (used only in non-HTTPS fallback mode)."""
    token = request.query.get("t", "").strip()
    if not token:
        return _forbidden_html("پیوند ورود وجود ندارد. دوباره دکمه نمودار را در ربات تلگرام بزنید.")
    ok = await db.check_auth_token(token, config.ALLOWED_USER_ID, consume=True)
    if not ok:
        return _forbidden_html("این پیوند منقضی شده یا قبلاً استفاده شده است.")
    sess_id = await db.create_session(config.ALLOWED_USER_ID, ttl_seconds=1800)
    resp = web.HTTPFound(location="/chart")
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        sess_id,
        httponly=True,
        samesite="Strict",
        secure=config.APP_PUBLIC_URL.startswith("https://"),
        max_age=1800,
        path="/",
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def handle_chart(request: web.Request) -> web.Response:
    """Serve empty dashboard shell (ZERO financial data in HTML; auth enforced on /api/dashboard)."""
    if not config.REQUIRE_TG_WEBAPP_INITDATA:
        cookie_sess = request.cookies.get(SESSION_COOKIE_NAME, "")
        if not await db.validate_session(cookie_sess, config.ALLOWED_USER_ID):
            return _forbidden_html()

    html_path = config.STATIC_DIR / "dashboard.html"
    if not html_path.exists():
        return web.Response(text="Dashboard template missing", status=500)
    html_text = html_path.read_text(encoding="utf-8")
    mode_flag = "true" if config.REQUIRE_TG_WEBAPP_INITDATA else "false"
    html_text = html_text.replace("__REQUIRE_TG_INITDATA__", mode_flag)
    return web.Response(
        text=html_text,
        status=200,
        content_type="text/html",
        charset="utf-8",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0, s-maxage=0",
            "Pragma": "no-cache",
            "Expires": "0",
            "Surrogate-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Robots-Tag": "noindex, nofollow",
            "Referrer-Policy": "no-referrer",
        },
    )


async def handle_api_dashboard(request: web.Request) -> web.Response:
    """Strictly protected data endpoint: requires Telegram HMAC-signed initData for ALLOWED_USER_ID."""
    try:
        body = await request.json()
    except Exception:
        body = {}

    cookie_sess = request.cookies.get(SESSION_COOKIE_NAME, "")
    authenticated = False
    new_session_id: Optional[str] = None

    if config.REQUIRE_TG_WEBAPP_INITDATA:
        init_data = str(body.get("initData") or "").strip()
        user_obj = verify_tg_init_data(
            init_data, config.TELEGRAM_WALLET_BOT_TOKEN, config.ALLOWED_USER_ID
        )
        if user_obj is not None:
            authenticated = True
            if not await db.validate_session(cookie_sess, config.ALLOWED_USER_ID):
                new_session_id = await db.create_session(config.ALLOWED_USER_ID, ttl_seconds=1800)
    else:
        if await db.validate_session(cookie_sess, config.ALLOWED_USER_ID):
            authenticated = True

    if not authenticated:
        return web.json_response(
            {
                "error": "دسترسی تایید نشد. این صفحه فقط از طریق دکمه داخل ربات تلگرام برای مالک باز می‌شود."
            },
            status=403,
            headers={"Cache-Control": "no-store"},
        )

    payload = await portfolio.build_dashboard_payload()
    resp = web.json_response(
        payload,
        status=200,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "X-Content-Type-Options": "nosniff",
        },
    )
    if new_session_id:
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            new_session_id,
            httponly=True,
            samesite="Strict",
            secure=config.APP_PUBLIC_URL.startswith("https://"),
            max_age=1800,
            path="/",
        )
    return resp


async def handle_static(request: web.Request) -> web.Response:
    filename = request.match_info.get("filename", "")
    if filename not in (
        "lightweight-charts.standalone.production.js",
        "Vazirmatn.woff2",
    ):
        return web.Response(status=404)
    path = config.STATIC_DIR / filename
    if not path.exists():
        return web.Response(status=404)
    return web.FileResponse(
        path,
        headers={
            "Cache-Control": "public, max-age=604800",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def handle_favicon(_request: web.Request) -> web.Response:
    return web.Response(status=204)


async def handle_root(_request: web.Request) -> web.Response:
    return _forbidden_html()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/favicon.ico", handle_favicon)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/auth", handle_auth)
    app.router.add_get("/chart", handle_chart)
    app.router.add_post("/api/dashboard", handle_api_dashboard)
    app.router.add_get("/static/{filename}", handle_static)
    return app
