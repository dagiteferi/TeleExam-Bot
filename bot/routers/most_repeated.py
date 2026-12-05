"""🔁 Most Repeated: the topics asked again and again in past exit exams.

Flow (always the student's own department, chosen automatically by the backend):
    🔁 Most Repeated  ->  course list  ->  topics of a course  ->  topic  ->  ▶️ practise its questions
Free students open the top few topics of each course, PRO more, and PRO + the add-on every topic.
Locked topics show only how often they were asked; "🔓 Unlock" explains what to buy.

Callback data (all short, well under Telegram's 64 bytes):
    mr:home              course list           mr:c:<course_id>   topics of a course
    mr:t:<topic_id>      one topic             mr:go:<topic_id>   start practice
    mr:u                 unlock screen         mr:pay             pay the add-on
"""
from __future__ import annotations

from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.config import settings
from bot.routers.payment import MOST_REPEATED_KIND, _send_payment_info
from bot.routers.sessions import send_question
from bot.services.api_client import ApiResult, api_client
from bot.states.session_states import ExamSession
from bot.utils.text import esc

router = Router()

MENU_TEXT = "🔁 Most Repeated"
LINE = "━━━━━━━━━━━━━━━━━━"
NAME_LIMIT = 38      # course / topic names inside buttons
STATE_COURSE = "mr_course_id"


# ─── Small helpers ───────────────────────────────────────────────────────────

def _clip(text: Optional[str], limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def _keyboard(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _header(*parts: Optional[str]) -> str:
    """'🔁 Most Repeated › Course name' as a bold first line, then a rule."""
    crumbs = " › ".join(esc(p) for p in (MENU_TEXT, *parts) if p)
    return f"<b>{crumbs}</b>\n{LINE}"


def _exams_text(exams: list[str]) -> str:
    return " · ".join(esc(e) for e in exams)


# ─── Screens (text + buttons, no API calls) ──────────────────────────────────

def courses_screen(data: dict) -> tuple[str, InlineKeyboardMarkup]:
    courses = data.get("courses") or []
    lines = [_header(), f"🎓 <b>{esc(data.get('department') or 'Your department')}</b>", "",
             "The topics that came again and again in past exit exams. "
             "Study these first — they are the most likely to come back."]
    if not courses:
        lines += ["", "No repeated topics in your department yet. Please check again later."]
    else:
        lines += ["", "Choose a course:", "🔥 = topics asked in 2+ exams"]
        if any(c["open_topics"] < c["repeated_topics"] and not c.get("locked") for c in courses):
            lines.append("🔥 3/9 = you can open 3 of 9 topics")
        locked = sum(1 for c in courses if c.get("locked"))
        if locked:
            lines.append(f"🔒 {_plural(locked, 'more course')} {'is' if locked == 1 else 'are'} locked for your plan.")
    rows = []
    for c in courses:
        if c.get("locked"):
            rows.append([_button(f"🔒 {_clip(c['name'], NAME_LIMIT)} · 🔥 {c['repeated_topics']}", "mr:u")])
            continue
        count = (f"{c['open_topics']}/{c['repeated_topics']}" if c["open_topics"] < c["repeated_topics"]
                 else f"{c['repeated_topics']}")
        rows.append([_button(f"{_clip(c['name'], NAME_LIMIT)} · 🔥 {count}", f"mr:c:{c['course_id']}")])
    if (data.get("access") or {}).get("unlock"):
        rows.append([_button("🔓 Unlock more courses and topics", "mr:u")])
    return "\n".join(lines), _keyboard(rows)


def topics_screen(data: dict) -> tuple[str, InlineKeyboardMarkup]:
    topics = data.get("topics") or []
    lines = [_header(_clip(data.get("course"), 60))]
    if not topics:
        lines += ["", "No repeated topics in this course yet."]
    else:
        lines += ["", "Most repeated first. Tap a topic to see where it was asked and practise it:"]
        locked = sum(1 for t in topics if t["locked"])
        if locked:
            lines.append(f"🔒 {_plural(locked, 'more topic')} {'is' if locked == 1 else 'are'} locked.")
    rows = []
    for t in topics:
        if t["locked"] or not t.get("topic_id"):
            rows.append([_button(f"🔒 Locked topic · {t['exam_count']} exams", "mr:u")])
        else:
            rows.append([_button(f"🔥 {_clip(t['title'], NAME_LIMIT)} · {t['exam_count']} exams",
                                 f"mr:t:{t['topic_id']}")])
    if any(t["locked"] for t in topics):
        rows.append([_button("🔓 Unlock all topics", "mr:u")])
    rows.append([_button("⬅️ Courses", "mr:home")])
    return "\n".join(lines), _keyboard(rows)


def topic_screen(course: Optional[str], topic: dict) -> tuple[str, InlineKeyboardMarkup]:
    lines = [_header(_clip(course, 40)), "", f"🔥 <b>{esc(topic['title'])}</b>"]
    if topic.get("summary"):
        lines += ["", f"💡 {esc(topic['summary'])}"]
    lines += ["", f"📄 Asked in <b>{_plural(topic['exam_count'], 'exam')}</b>: {_exams_text(topic.get('exams') or [])}",
              f"📝 {_plural(topic['question_count'], 'past question')} to practise"]
    rows = [[_button(f"▶️ Practise these {_plural(topic['question_count'], 'question')}", f"mr:go:{topic['topic_id']}")],
            [_button("⬅️ Topics", f"mr:c:{topic['course_id']}")]]
    return "\n".join(lines), _keyboard(rows)


def unlock_screen(access: dict) -> tuple[str, InlineKeyboardMarkup]:
    offer = access.get("unlock")
    back = [_button("⬅️ Courses", "mr:home")]
    if not offer:
        return f"{_header('🔓 Unlock')}\n\n✅ Every course and topic is already open for you.", _keyboard([back])
    now = _limits_line(access.get("courses"), access.get("per_course"))
    now = f"Now you can open {now}.\n\n" if now else ""
    addon = offer["addon_price_birr"]
    if offer["next"] == "addon":
        text = (f"{_header('🔓 Unlock')}\n\n{now}"
                f"🔓 <b>Unlock everything for {addon} Birr</b>\n"
                "Every course and every repeated topic of your department opens for you. "
                "It stays open as long as your PRO.")
        return text, _keyboard([[_button(f"🔓 Unlock all for {addon} Birr", "mr:pay")], back])
    pro_price = offer.get("pro_price_birr") or settings.PRO_PRICE_BIRR
    pro_shows = _limits_line(offer.get("pro_courses"), offer.get("pro_per_course")) or "more courses and topics"
    text = (f"{_header('🔓 Unlock')}\n\n{now}"
            f"💎 <b>PRO</b> ({pro_price} Birr) shows {pro_shows}, plus all exams, AI Tutor and study plans.\n"
            f"Then <b>+{addon} Birr</b> unlocks every Most Repeated course and topic.")
    return text, _keyboard([[_button(f"💎 Upgrade to PRO — {pro_price} Birr", "buy_pro")], back])


def _limits_line(courses: Optional[int], per_course: Optional[int]) -> str:
    """'<b>2</b> courses and the top <b>3</b> topics of each' (None = all)."""
    course_part = f"<b>{_plural(courses, 'course')}</b>" if courses is not None else "every course"
    if per_course is None:
        return f"{course_part} with all their topics" if courses is not None else ""
    return f"{course_part} and the top <b>{per_course}</b> topics of each"


OFF_TEXT = f"{_header()}\n\n⏳ Most Repeated is not available right now. Please check again later."
NEED_DEPARTMENT_TEXT = f"{_header()}\n\nPlease use /start to choose your department first."
ERROR_TEXT = "⚠️ Couldn't load Most Repeated right now. Please try again in a moment."


# ─── Sending / editing ───────────────────────────────────────────────────────

async def _show(target: Message, text: str, keyboard: Optional[InlineKeyboardMarkup], *, edit: bool) -> None:
    """Edit the current message when navigating, send a new one when opening from the menu."""
    if edit:
        try:
            await target.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
            return
        except TelegramBadRequest:
            pass  # e.g. "message is not modified" or too old to edit: fall back to a new message
    await target.answer(text, parse_mode="HTML", reply_markup=keyboard)


async def _show_problem(target: Message, result: ApiResult, *, edit: bool) -> None:
    """One place that turns a backend error into the right screen."""
    code = result.error_code
    if code == "most_repeated_off":
        await _show(target, OFF_TEXT, None, edit=edit)
    elif code == "department_required":
        await _show(target, NEED_DEPARTMENT_TEXT, None, edit=edit)
    elif code == "most_repeated_locked":
        text, keyboard = unlock_screen({"unlock": result.error.get("unlock")})
        await _show(target, text, keyboard, edit=edit)
    elif code in ("course_not_found", "topic_not_found"):
        # The student switched department, or an admin hid the topic: start again from the course list.
        await _show(target, f"{_header()}\n\nThis is no longer available. Tap below to see your courses.",
                    _keyboard([[_button("⬅️ Courses", "mr:home")]]), edit=edit)
    else:
        await _show(target, ERROR_TEXT, _keyboard([[_button("🔄 Try again", "mr:home")]]), edit=edit)


async def _load_courses(telegram_id: int) -> ApiResult:
    return await api_client.call("GET", "/api/most-repeated/courses", telegram_id)


async def _load_topics(telegram_id: int, course_id: str) -> ApiResult:
    return await api_client.call("GET", f"/api/most-repeated/courses/{course_id}/topics", telegram_id)


async def show_courses(target: Message, telegram_id: int, *, edit: bool) -> None:
    result = await _load_courses(telegram_id)
    if not result.ok:
        await _show_problem(target, result, edit=edit)
        return
    text, keyboard = courses_screen(result.data)
    await _show(target, text, keyboard, edit=edit)


# ─── Handlers ────────────────────────────────────────────────────────────────

@router.message(F.text == MENU_TEXT)
async def open_most_repeated(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return
    await show_courses(message, message.from_user.id, edit=False)


@router.callback_query(F.data == "mr:home")
async def back_to_courses(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    await show_courses(callback.message, callback.from_user.id, edit=True)


@router.callback_query(F.data.startswith("mr:c:"))
async def open_course(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    course_id = callback.data.removeprefix("mr:c:")
    result = await _load_topics(callback.from_user.id, course_id)
    if not result.ok:
        await _show_problem(callback.message, result, edit=True)
        return
    await state.update_data(**{STATE_COURSE: course_id})
    text, keyboard = topics_screen(result.data)
    await _show(callback.message, text, keyboard, edit=True)


@router.callback_query(F.data.startswith("mr:t:"))
async def open_topic(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    topic_id = callback.data.removeprefix("mr:t:")
    course_id = (await state.get_data()).get(STATE_COURSE)
    result = await _load_topics(callback.from_user.id, course_id) if course_id else None
    topic = None
    if result and result.ok:
        topic = next((t for t in result.data.get("topics", []) if t.get("topic_id") == topic_id), None)
    if topic is None:
        # Lost the course (old button after a restart) or the topic is no longer open: start again.
        if result is not None and not result.ok:
            await _show_problem(callback.message, result, edit=True)
        else:
            await show_courses(callback.message, callback.from_user.id, edit=True)
        return
    text, keyboard = topic_screen(result.data.get("course"), {**topic, "course_id": course_id})
    await _show(callback.message, text, keyboard, edit=True)


@router.callback_query(F.data.startswith("mr:go:"))
async def practise_topic(callback: CallbackQuery, state: FSMContext) -> None:
    """Start a normal practice session over the topic's questions; the usual question screens take over."""
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    topic_id = callback.data.removeprefix("mr:go:")
    result = await api_client.call("POST", "/api/sessions/start", callback.from_user.id,
                                   payload={"mode": "practice", "common_topic_id": topic_id})
    if result.status == 409 and result.error_code == "active_session_exists":
        session_id = result.error["session_id"]
        await callback.message.answer("You have an unfinished practice on this topic. Resuming...")
    elif result.ok:
        session_id = result.data["session_id"]
        await callback.message.answer(
            f"🔁 <b>Most Repeated practice</b>\n{_plural(result.data['question_count'], 'question')} "
            "that came again and again in past exit exams. Good luck! 🍀",
            parse_mode="HTML",
        )
    else:
        await _show_problem(callback.message, result, edit=False)
        return
    await state.update_data(session_id=session_id, mode="practice")
    await state.set_state(ExamSession.active)
    await send_question(callback.message, state, session_id, callback.from_user.id)


@router.callback_query(F.data == "mr:u")
async def unlock(callback: CallbackQuery) -> None:
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    result = await _load_courses(callback.from_user.id)
    if not result.ok:
        await _show_problem(callback.message, result, edit=True)
        return
    text, keyboard = unlock_screen(result.data.get("access") or {})
    await _show(callback.message, text, keyboard, edit=True)


@router.callback_query(F.data == "mr:pay")
async def pay_addon(callback: CallbackQuery, state: FSMContext) -> None:
    """PRO student buys the add-on: the normal bank + receipt flow, with kind = most_repeated."""
    if not callback.from_user or not callback.message:
        return
    await callback.answer()
    result = await _load_courses(callback.from_user.id)
    if not result.ok:
        await _show_problem(callback.message, result, edit=False)
        return
    offer = (result.data.get("access") or {}).get("unlock")
    if not offer or offer.get("next") != "addon":
        # Already unlocked, or not PRO yet: show the right screen instead of a payment page.
        text, keyboard = unlock_screen(result.data.get("access") or {})
        await _show(callback.message, text, keyboard, edit=False)
        return
    await state.update_data(payment_kind=MOST_REPEATED_KIND)
    await _send_payment_info(callback.message, callback.from_user.id, kind=MOST_REPEATED_KIND,
                             price=offer["addon_price_birr"])
