"""Push a new main menu to every student after a deploy, so nobody has to press /start.

When MENU_VERSION changes, students still have the old reply keyboard on their phone. The
AutoUpsert middleware already fixes that on their next tap; this task does it right away,
without the student doing anything:

  * runs once per MENU_VERSION (a Redis lock), even if several bot instances start;
  * never interrupts a student who is in an exam, AI chat, payment upload or onboarding
    (they get the new menu on their next tap, as before);
  * sends at most ~20 messages per second (Telegram's limit is 30);
  * a student who blocked the bot is marked done and never retried.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from bot.keyboards.reply import MENU_VERSION, MenuState, main_menu_keyboard
from bot.notify import _is_busy_now, user_state

UPDATED_TEXT = "✨ TeleExam AI has been updated. Your menu now shows the latest options."
SEND_INTERVAL_SECONDS = 0.05          # ~20 messages per second
LOCK_SECONDS = 6 * 60 * 60            # one run per version; another instance waits this long


async def _send_menu(bot: Bot, dp: Dispatcher, telegram_id: int) -> str:
    """Returns sent / skipped / busy / blocked for one student."""
    state = user_state(bot, dp, telegram_id)
    data = await state.get_data()
    if data.get("menu_version") == MENU_VERSION or not data.get("department_id"):
        return "skipped"            # already current, or never finished onboarding
    if await _is_busy_now(state):
        return "busy"               # the middleware sends it on their next tap
    try:
        await bot.send_message(telegram_id, UPDATED_TEXT,
                               reply_markup=main_menu_keyboard(MenuState.from_profile(data)))
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await _send_menu(bot, dp, telegram_id)
    except TelegramForbiddenError:
        await state.update_data(menu_version=MENU_VERSION)   # blocked the bot: don't try again
        return "blocked"
    await state.update_data(menu_version=MENU_VERSION)
    return "sent"


async def push_menu_update(bot: Bot, dp: Dispatcher) -> None:
    """Background task started once at bot startup."""
    redis = getattr(dp.storage, "redis", None)
    if redis is None:
        return                      # in-memory storage (local development): nothing to scan
    if not await redis.set(f"menu_update:{bot.id}:v{MENU_VERSION}", "1", nx=True, ex=LOCK_SECONDS):
        return                      # another instance already pushes (or pushed) this version
    await asyncio.sleep(10)         # let the bot finish starting up first
    counts = {"sent": 0, "skipped": 0, "busy": 0, "blocked": 0, "failed": 0}
    # FSM data keys: fsm:<bot_id>:<chat_id>:<user_id>:default:data (private chats: chat == user)
    async for key in redis.scan_iter(match=f"fsm:{bot.id}:*:default:data", count=500):
        parts = (key.decode() if isinstance(key, bytes) else key).split(":")
        if len(parts) != 6 or parts[2] != parts[3] or not parts[2].isdigit():
            continue
        try:
            result = await _send_menu(bot, dp, int(parts[2]))
        except Exception:
            logging.warning("Menu update failed for user %s", parts[2], exc_info=True)
            result = "failed"
        counts[result] += 1
        if result == "sent":
            await asyncio.sleep(SEND_INTERVAL_SECONDS)
    logging.info("Menu update v%s pushed: %s", MENU_VERSION, counts)
