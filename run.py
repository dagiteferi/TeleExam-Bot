import asyncio
import logging
import argparse

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

from bot.config import settings
from bot.main import get_bot_and_dispatcher
from bot.health import make_health_handler
from bot.notify import make_notify_handler, make_wake_handler, run_announcement_sender
from bot.menu_update import push_menu_update
from bot.services.api_client import api_client
from bot.webhook_guard import guard_webhook

# Configure logging
logging.basicConfig(level=logging.INFO)


def build_webhook_url() -> str:
    base_url = str(settings.BOT_PUBLIC_URL).rstrip("/")
    path = settings.WEBHOOK_PATH.lstrip("/")
    return f"{base_url}/{path}"


async def on_startup_webhook(dispatcher: Dispatcher, bot: Bot) -> None:
    """
    Sets up the webhook URL for the Telegram bot on startup.
    """
    webhook_url = build_webhook_url()
    logging.info(f"Setting webhook to: {webhook_url}")
    await bot.set_webhook(webhook_url, secret_token=settings.WEBHOOK_SECRET)
    logging.info("Webhook set successfully.")


KEEP_AWAKE_INTERVAL_SECONDS = 10 * 60  # Render's free tier sleeps after 15 idle minutes


async def keep_awake() -> None:
    """
    Pings this bot's own public /health URL so Render's free tier never sees 15 idle
    minutes and puts it to sleep. It must go through the public URL: Render only counts
    traffic that comes in from outside, so calling localhost would not help.
    """
    if not settings.BOT_PUBLIC_URL:
        return
    url = f"{str(settings.BOT_PUBLIC_URL).rstrip('/')}/health"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        while True:
            await asyncio.sleep(KEEP_AWAKE_INTERVAL_SECONDS)
            try:
                async with session.get(url) as response:
                    if response.status != 200:
                        logging.warning("Keep-awake ping to %s returned %s", url, response.status)
            except Exception as e:
                logging.warning("Keep-awake ping to %s failed: %s", url, e)


async def health(request: web.Request) -> web.Response:
    return web.json_response({"status": "ok", "webhook_guard": bool(settings.BOT_PUBLIC_URL)})


async def on_shutdown_webhook(dispatcher: Dispatcher, bot: Bot) -> None:
    """
    Closes the aiohttp.ClientSession and logs bot shutdown on exit.
    """
    logging.info("Shutting down bot and closing API client session...")
    await api_client.close_session()  # Close the custom API client session
    await bot.session.close()  # Close aiogram's internal aiohttp session
    logging.info("Bot shutdown complete.")


async def start_webhook_server() -> None:
    """
    Initializes the bot and starts the aiohttp web server for webhooks.
    """
    # Initialize bot and dispatcher from bot.main
    bot, dp = await get_bot_and_dispatcher()

    # Register startup and shutdown hooks for webhook specific actions
    dp.startup.register(on_startup_webhook)
    # Deliver admin announcements in the background (kept referenced so it isn't garbage-collected)
    announcement_task = asyncio.create_task(run_announcement_sender(bot, dp))
    keep_awake_task = asyncio.create_task(keep_awake())  # noqa: F841 (keep a reference)
    # After a deploy that changed the menu, push the new menu to every student (no /start needed)
    menu_update_task = asyncio.create_task(push_menu_update(bot, dp))  # noqa: F841 (keep a reference)
    dp.shutdown.register(on_shutdown_webhook)

    # Create aiohttp web application
    app = web.Application()

    # Create a request handler for aiogram
    webhook_requests_handler = SimpleRequestHandler(
        dispatcher=dp,
        bot=bot,
        secret_token=settings.WEBHOOK_SECRET,
    )

    # Register webhook handler on specified path
    webhook_requests_handler.register(app, path=settings.WEBHOOK_PATH)

    # Uptime pingers hit this so Render's free tier doesn't put the bot to sleep
    app.router.add_get("/health", health)

    # Backend → bot relay for admin notifications (payment approved/rejected, etc.)
    app.router.add_post("/internal/notify", make_notify_handler(bot, dp))
    app.router.add_post("/internal/announcements/wake", make_wake_handler())
    # Admin dashboard System Health page (via the backend)
    app.router.add_get("/internal/health", make_health_handler(bot, dp))

    # Setup aiogram application (this registers the dispatcher's handlers with aiohttp)
    setup_application(app, dp, bot=bot)

    # Start aiohttp web server
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.HOST, settings.PORT)
    logging.info(f"Starting webhook server on {settings.HOST}:{settings.PORT}")
    await site.start()
    if settings.BOT_PUBLIC_URL:
        guard_task = asyncio.create_task(  # noqa: F841 (keep a reference)
            guard_webhook(bot, build_webhook_url(), settings.WEBHOOK_SECRET)
        )

    # Keep the server running indefinitely
    # This prevents the main asyncio loop from exiting
    while True:
        await asyncio.sleep(3600)  # Sleep for an hour, or until interrupted


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TeleExam AI Telegram Bot")
    parser.add_argument(
        "--polling",
        action="store_true",
        help="Run the bot in polling mode for local development",
    )
    args = parser.parse_args()

    if args.polling:
        async def start_polling():
            bot, dp = await get_bot_and_dispatcher()
            logging.info("Dropping webhook and starting bot in polling mode...")
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)

        try:
            asyncio.run(start_polling())
        except KeyboardInterrupt:
            logging.info("Bot stopped by user.")
        except Exception as e:
            logging.exception("An error occurred while running the bot in polling mode.")
    else:
        try:
            asyncio.run(start_webhook_server())
        except KeyboardInterrupt:
            logging.info("Webhook server stopped by user.")
        except Exception as e:
            logging.exception("An error occurred while running the webhook server.")
