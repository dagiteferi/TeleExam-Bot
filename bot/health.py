"""
GET /internal/health — the admin dashboard's System Health page asks the bot (through
the backend) how it is doing: Telegram webhook status and the bot's Redis usage.
"""
import asyncio
import logging
import secrets
import time

from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.redis import RedisStorage

from bot.config import settings

STARTED_AT = time.time()


async def _webhook_info(bot: Bot) -> dict:
    try:
        info = await asyncio.wait_for(bot.get_webhook_info(), timeout=10)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    return {
        "ok": True,
        "url": info.url or "",
        "pending_update_count": info.pending_update_count,
        "last_error_message": info.last_error_message,
        "last_error_date": int(info.last_error_date.timestamp()) if info.last_error_date else None,
    }


async def _redis_info(dp: Dispatcher) -> dict:
    storage = dp.storage
    if not isinstance(storage, RedisStorage):
        return {"ok": False, "error": "in-memory storage (no Redis)"}
    redis = storage.redis
    try:
        started = time.perf_counter()
        await asyncio.wait_for(redis.ping(), timeout=5)
        latency_ms = round((time.perf_counter() - started) * 1000)
        stats = await asyncio.wait_for(redis.info("stats"), timeout=5)
        memory = await asyncio.wait_for(redis.info("memory"), timeout=5)
        keys = await asyncio.wait_for(redis.dbsize(), timeout=5)
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
    return {
        "ok": True,
        "latency_ms": latency_ms,
        "total_commands_processed": stats.get("total_commands_processed"),
        "used_memory_bytes": memory.get("used_memory"),
        "keys": keys,
    }


def make_health_handler(bot: Bot, dp: Dispatcher):
    async def health_handler(request: web.Request) -> web.Response:
        if not secrets.compare_digest(request.headers.get("X-Telegram-Secret", ""), settings.BACKEND_SECRET):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        try:
            webhook, redis = await asyncio.gather(_webhook_info(bot), _redis_info(dp))
        except Exception as e:  # never fail the health check itself
            logging.exception("Health check failed")
            return web.json_response({"ok": False, "error": str(e)[:300]}, status=500)
        return web.json_response(
            {
                "ok": True,
                "bot_id": bot.id,
                "started_at": int(STARTED_AT),
                "uptime_seconds": int(time.time() - STARTED_AT),
                "expected_webhook_url": (
                    f"{str(settings.BOT_PUBLIC_URL).rstrip('/')}/{settings.WEBHOOK_PATH.lstrip('/')}"
                    if settings.BOT_PUBLIC_URL
                    else None
                ),
                "webhook": webhook,
                "redis": redis,
            }
        )

    return health_handler
