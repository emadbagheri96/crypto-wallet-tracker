import asyncio
import logging
import signal
import ssl

from aiohttp import web

import bot
import config
import db
import web as web_mod

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# Prevent httpx from logging Telegram Bot API URLs containing the bot token
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


async def main() -> None:
    config.validate_config(require_bot=True)

    await db.init_db()

    # Build and start aiohttp web server
    aio_app = web_mod.create_app()
    runner = web.AppRunner(aio_app)
    await runner.setup()

    ssl_ctx = None
    if config.TLS_CERT_PATH and config.TLS_KEY_PATH:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(config.TLS_CERT_PATH, config.TLS_KEY_PATH)

    site = web.TCPSite(runner, config.WEB_HOST, config.WEB_PORT, ssl_context=ssl_ctx)
    await site.start()
    scheme = "https" if ssl_ctx else "http"
    logger.info(
        "Web dashboard listening on %s://%s:%s (public=%s, require_tg_initdata=%s)",
        scheme,
        config.WEB_HOST,
        config.WEB_PORT,
        config.APP_PUBLIC_URL,
        config.REQUIRE_TG_WEBAPP_INITDATA,
    )

    # Build and start Telegram bot polling + job queue
    tg_app = bot.build_application()
    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling(drop_pending_updates=True)
    logger.info("Telegram bot started for owner_id=%s", config.ALLOWED_USER_ID)

    # Log scheduled jobs
    for job in tg_app.job_queue.jobs():
        logger.info("Scheduled job: %s next_t=%s", job.name, job.next_t)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()
    logger.info("Shutting down gracefully...")
    await tg_app.updater.stop()
    await tg_app.stop()
    await tg_app.shutdown()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
