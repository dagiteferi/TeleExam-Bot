from typing import Any, Dict, List, Literal, Optional

import logging

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from pydantic import BaseModel

from bot.keyboards.inline import (
    course_selection_keyboard,
    exam_selection_keyboard,
    pro_plan_keyboard,
    question_choices_keyboard,
    session_action_keyboard,
)
from bot.config import settings
from bot.keyboards.reply import MAIN_MENU_TEXTS, main_menu_keyboard
from bot.services.api_client import api_client
from bot.states.session_states import ExamSession
from bot.utils.text import answer_long, esc, MAX_MESSAGE_LENGTH
from bot.utils.watermark import embed_watermark

logger = logging.getLogger(__name__)

router = Router()


# Pydantic models for backend responses
class SessionStartResponse(BaseModel):
    session_id: str


class QuestionPayload(BaseModel):
    question_id: str
    index: int
    total: int
    prompt: Optional[str] = None
    options: List[str]
    qtoken: str
    year: Optional[int] = None
    semester: Optional[str] = None
    is_bookmarked: bool = False


class GetQuestionResponse(BaseModel):
    session_id: str
    question: QuestionPayload


class AnswerResponse(BaseModel):
    is_correct: Optional[bool] = None
    correct_choice: Optional[str] = None
    explanation: Optional[str] = None


class SessionSubmitResponse(BaseModel):
    score: int
    total_questions: int
    message: str
    score_percent: float # Added for extra info


CHOICE_LABELS = ["A", "B", "C", "D", "E", "F"]


def _format_question_message(question: QuestionPayload, mode: str) -> str:
    """Formats question text with number, choices, and mode badge."""
    q_num = question.index + 1
    q_total = question.total
    mode_icon = "📋" if mode == "exam" else "✏️"

    # Header line: progress and mode
    header = f"{mode_icon}  <b>Question {q_num} of {q_total}</b>"
    divider = "━" * 30

    # Question text (bold)
    question_text = f"<b>{esc(question.prompt or 'No question text provided.')}</b>"

    # Each option on its own line
    options_lines = []
    for i, option_text in enumerate(question.options):
        label = CHOICE_LABELS[i] if i < len(CHOICE_LABELS) else str(i + 1)
        options_lines.append(f"<b>{label})</b>  {esc(option_text)}")

    options_block = "\n\n".join(options_lines)

    # Historical Context (if available)
    context_footer = ""
    if question.year and question.semester:
        context_footer = f"<i>Source: {esc(question.year)} - {esc(question.semester.title())}</i>\n"

    return (
        f"{header}\n"
        f"{divider}\n"
        f"{context_footer}"
        f"{divider}\n\n"
        f"{question_text}\n\n"
        f"{divider}\n\n"
        f"{options_block}\n\n"
        f"{divider}\n"
        f"<i>👆 Tap your answer below</i>"
    )


async def send_question(
    message: Message, state: FSMContext, session_id: str, telegram_id: int
) -> None:
    """Helper to fetch and send the next question to the user."""
    question_wrapped = await api_client.get(
        path=f"/api/sessions/{session_id}/question",
        telegram_id=telegram_id,
        response_model=GetQuestionResponse,
    )

    if not question_wrapped:
        await message.answer(
            "Failed to fetch question. Please try again later.",
            reply_markup=main_menu_keyboard(),
        )
        await state.clear()
        return
    # Handle dictionary (error) response or model instance
    if isinstance(question_wrapped, dict):
        # Extract error message if present
        detail = question_wrapped.get("detail", question_wrapped.get("error", {}))
        msg = detail.get("message") if isinstance(detail, dict) else str(detail)
        await message.answer(f"⚠️  {esc(msg or 'Unexpected error fetching question.')}")
        await state.clear()
        return

    question = question_wrapped.question
    user_data = await state.get_data()
    mode = user_data.get("mode", "exam")

    has_next = (question.index + 1 < question.total)

    import time
    # One write instead of two: question_sent_at is the send timestamp (for bot speed detection)
    await state.update_data(
        question_id=question.question_id,
        qtoken=question.qtoken,
        has_next=has_next,
        is_practice=(mode == "practice"),
        question_options=question.options,
        is_bookmarked=question.is_bookmarked,
        question_sent_at=time.time(),
    )
    # Set state to waiting_for_answer so the user can actually answer the question
    await state.set_state(ExamSession.waiting_for_answer)

    keyboard = question_choices_keyboard(
        question.question_id,
        question.options,
        question.qtoken,
        session_id=session_id,
        is_practice_mode=(mode == "practice"),
    )

    question_text = _format_question_message(question, mode)
    # Embed invisible watermark with user's telegram_id for scraper tracing
    watermarked_text = embed_watermark(question_text, telegram_id)

    await message.answer(
        watermarked_text,
        reply_markup=keyboard,
        parse_mode="HTML",
        protect_content=True,
    )


@router.message(F.text == "📝 Exam Mode")
@router.message(F.text == "🎯 Practice Mode")
async def start_session_handler(message: Message, state: FSMContext) -> None:
    """
    Handles starting a new exam or practice session based on user's menu choice.
    """
    if not message.from_user:
        return

    mode: Literal["exam", "practice"]
    if message.text == "📝 Exam Mode":
        mode = "exam"
    elif message.text == "🎯 Practice Mode":
        mode = "practice"
    else:
        await message.answer("Invalid session type. Please choose from the menu.")
        return

    # Fetch stored department_id from FSM state
    user_data = await state.get_data()
    department_id = user_data.get("department_id")

    # Fallback: recover department_id from backend if lost from in-memory FSM state
    if not department_id:
        user_profile = await api_client.post(
            path="/api/users/upsert",
            telegram_id=message.from_user.id,
            payload={
                "telegram_id": message.from_user.id,
                "first_name": message.from_user.first_name,
                "last_name": message.from_user.last_name,
                "telegram_username": message.from_user.username,
            },
            timeout=5,
        )
        if user_profile and user_profile.get("department_id"):
            department_id = user_profile.get("department_id")
            await state.update_data(
                department_id=department_id,
                department_name=user_profile.get("department_name"),
                user_id=user_profile.get("user_id"),
                is_pro=user_profile.get("is_pro", False),
            )

    if not department_id:
        await message.answer(
            "It looks like you haven't selected a department yet. "
            "Please use /start to choose your field of study first.",
            reply_markup=main_menu_keyboard(),
        )
        return

    await _show_mode_options(message, state, mode)


async def _show_mode_options(message: Message, state: FSMContext, mode: str) -> None:
    """Lists the exams (exam mode) or courses (practice mode) of the department being studied."""
    user_data = await state.get_data()
    department_id = _study_department_id(user_data)
    telegram_id = message.chat.id

    # Dual-degree students switch departments, so say which one this list is for.
    header = ""
    if user_data.get("has_dual_access"):
        name = user_data.get("active_department_name") or user_data.get("department_name") or ""
        header = f"📚 <b>{esc(name.title())}</b> (change with 🔄 Switch Department)\n\n"

    if mode == "exam":
        exams = await api_client.get(
            path=f"/api/questions/discovery/department/{department_id}/exams",
            telegram_id=telegram_id,
        )

        if not exams:
            await message.answer(
                "Currently, there are no exams available for this department.",
                reply_markup=main_menu_keyboard(),
            )
            return

        await state.set_state(ExamSession.selecting_exam)
        await state.update_data(available_exams=exams)
        await message.answer(
            f"{header}Select an exam to start:",
            parse_mode="HTML",
            reply_markup=exam_selection_keyboard(exams),
        )
    else:
        courses = await api_client.get(
            path=f"/api/questions/discovery/courses?department_id={department_id}",
            telegram_id=telegram_id,
        )

        if not courses:
            await message.answer(
                "Currently, there are no courses available for practice.",
                reply_markup=main_menu_keyboard(),
            )
            return

        await state.set_state(ExamSession.selecting_course)
        await state.update_data(available_courses=courses)
        await message.answer(
            f"{header}Select a course to practice:",
            parse_mode="HTML",
            reply_markup=course_selection_keyboard(courses),
        )


async def _current_department_line(state: FSMContext) -> str:
    """'📚 Department: X' line for the department open now (empty if unknown)."""
    user_data = await state.get_data()
    name = user_data.get("active_department_name") or user_data.get("department_name")
    return f"📚 Department: <b>{esc(name.title())}</b>\n\n" if name else ""


def _study_department_id(user_data: Dict[str, Any]) -> Optional[str]:
    """The department being studied: the active one for dual-degree students, else the main one."""
    if user_data.get("has_dual_access") and user_data.get("active_department_id"):
        return user_data["active_department_id"]
    return user_data.get("department_id")


async def _locked_content_message(kind: str, req_tag: str, invite_count: int, bot_link: str) -> tuple[str, bool]:
    """
    Builds the locked-content text for an exam year (kind="year") or course (kind="course")
    from the backend's required_invites and the admin-configured invitation rules.
    Returns (text, invites_can_unlock).
    """
    rules = (await api_client.get_app_settings()).get("invitation_rules") or {}
    max_years = rules.get("max_invite_years", 1)
    years_word = f"{max_years} extra exam year{'s' if max_years != 1 else ''}"
    item = "this exam year" if kind == "year" else "this course"
    title = "This Exam Year" if kind == "year" else "This Course"
    invite_limit = (
        f"Invites can unlock only <b>{years_word}</b>. All other years need PRO."
        if kind == "year"
        else "Invites can unlock some courses, but never all of them. The rest need PRO."
    )
    pro_offer = (
        f"💎 <b>Pay {settings.PRO_PRICE_BIRR} Birr for PRO — no invites needed</b>\n"
        "  ✅ All exam years\n"
        "  ✅ All courses\n"
        "  ✅ All features"
    )

    if not req_tag.isdigit():
        # Invites can never unlock this item — PRO only
        return (
            f"💎  <b>{title} needs PRO</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"{invite_limit}\n"
            f"So {item} can only be opened by paying.\n\n"
            f"{pro_offer}"
        ), False

    required = int(req_tag)
    needed = max(1, required - invite_count)
    return (
        f"🔒  <b>{title} is Locked</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "You have two ways to open it:\n\n"
        "<b>1️⃣ Invite friends (free)</b>\n"
        f"  • Invite <b>{needed} more friend{'s' if needed > 1 else ''}</b> to unlock {item}.\n"
        f"  • 📊 Your invites: <b>{invite_count}</b> of <b>{required}</b> needed\n"
        f"  • ⚠️ {invite_limit}\n"
        "  • A friend counts only after they start the bot <b>and choose their department</b>.\n\n"
        "  👇 Your invite link:\n"
        f"  <code>{bot_link}</code>\n\n"
        "<b>2️⃣ Or skip the invites</b>\n"
        f"{pro_offer}"
    ), True


@router.callback_query(F.data.startswith("locked_course_"))
async def process_locked_course_selection(callback: CallbackQuery) -> None:
    """
    Handles selection of a locked course — shows a persistent message with invite link.
    """
    if not callback.from_user or not callback.message:
        await callback.answer()
        return

    await callback.answer()  # Dismiss the loading spinner immediately

    parts = callback.data.split("_")
    req_invites = parts[2] if len(parts) >= 3 else "pro"

    # Fetch user's referral info to get their personal invite link
    user_data = await api_client.post(
        path="/api/users/upsert",
        telegram_id=callback.from_user.id,
        payload={"telegram_id": callback.from_user.id},
    )

    invite_code = user_data.get("invite_code") if user_data else None
    invite_count = user_data.get("invite_count", 0) if user_data else 0
    bot_link = f"https://t.me/TeleExamAI_bot?start=ref_{invite_code}" if invite_code else "https://t.me/TeleExamAI_bot"
    share_url = f"https://t.me/share/url?url={bot_link}&text=Study%20better%20with%20TeleExam%20AI!%20Access%20past%20exams%20now."

    text, can_invite = await _locked_content_message("course", req_invites, invite_count, bot_link)

    rows = [[InlineKeyboardButton(text="📢 Share Invite Link", url=share_url)]] if can_invite else []
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows + [
        [InlineKeyboardButton(text=f"💎 Unlock everything with PRO — {settings.PRO_PRICE_BIRR} Birr", callback_data="buy_pro")],
        [InlineKeyboardButton(text="⬅️ Back to Courses", callback_data="back_to_courses")],
    ])

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data.startswith("select_course_"))
async def process_course_selection(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Handles selection of a specific course and starts a practice session.
    """
    if not callback.from_user or not callback.message:
        return

    # Always answer callback queries promptly to prevent Telegram timeout
    await callback.answer()

    # Extract course ID from callback data
    course_id = callback.data.split("_", 2)[2]
    user_data = await state.get_data()
    department_id = _study_department_id(user_data)

    await callback.message.edit_text("Initializing practice session...")

    # Start the session using the course_id. 
    # Note: Backend might require topic_id; we'll trial using course_id as topic_id if needed.
    res = await api_client.post(
        path="/api/sessions/start",
        telegram_id=callback.from_user.id,
        payload={
            "mode": "practice", 
            "department_id": department_id, 
            "course_id": course_id,
        },
        response_model=SessionStartResponse,
    )

    if not res:
        await callback.message.answer(
            "Failed to start practice session. Please try again later.",
            reply_markup=main_menu_keyboard(),
        )
        return

    # Handle active session conflict (409)
    if isinstance(res, dict) and res.get("detail", {}).get("error", {}).get("code") == "active_session_exists":
        session_id = res["detail"]["error"]["session_id"]
        await callback.message.answer("You have an active session. Resuming...")
    else:
        # Successful new session
        session_id = res.session_id

    await state.update_data(session_id=session_id, mode="practice")
    await state.set_state(ExamSession.active)
    await send_question(callback.message, state, session_id, callback.from_user.id)


@router.callback_query(F.data.startswith("locked_ex_"))
async def process_locked_exam_selection(callback: CallbackQuery) -> None:
    """
    Handles selection of a locked exam — shows a persistent message with invite link.
    """
    if not callback.from_user or not callback.message:
        await callback.answer()
        return

    await callback.answer()  # Dismiss the loading spinner immediately

    parts = callback.data.split("_")
    req_invites = parts[2] if len(parts) >= 3 else "pro"

    # Fetch user's referral info to get their personal invite link
    user_data = await api_client.post(
        path="/api/users/upsert",
        telegram_id=callback.from_user.id,
        payload={"telegram_id": callback.from_user.id},
    )

    invite_code = user_data.get("invite_code") if user_data else None
    invite_count = user_data.get("invite_count", 0) if user_data else 0
    bot_link = f"https://t.me/TeleExamAI_bot?start=ref_{invite_code}" if invite_code else "https://t.me/TeleExamAI_bot"
    share_url = f"https://t.me/share/url?url={bot_link}&text=Study%20better%20with%20TeleExam%20AI!%20Access%20past%20exams%20now."

    text, can_invite = await _locked_content_message("year", req_invites, invite_count, bot_link)

    rows = [[InlineKeyboardButton(text="📢 Share Invite Link", url=share_url)]] if can_invite else []
    keyboard = InlineKeyboardMarkup(inline_keyboard=rows + [
        [InlineKeyboardButton(text=f"💎 Unlock everything with PRO — {settings.PRO_PRICE_BIRR} Birr", callback_data="buy_pro")],
        [InlineKeyboardButton(text="⬅️ Back to Exams", callback_data="back_to_exams")],
    ])

    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)


@router.callback_query(F.data == "back_to_courses")
async def back_to_courses_handler(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Returns the user to the course selection list after dismissing the locked screen.
    """
    if not callback.from_user or not callback.message:
        await callback.answer()
        return

    await callback.answer()

    user_data = await state.get_data()
    department_id = _study_department_id(user_data)

    if not department_id:
        await callback.message.edit_text(
            "⚠️ Could not find your department. Please use /start to set it up again."
        )
        return

    courses = await api_client.get(
        path=f"/api/questions/discovery/courses?department_id={department_id}",
        telegram_id=callback.from_user.id,
    )

    if not courses:
        await callback.message.edit_text(
            "No courses found for your department. Please try again later."
        )
        return

    await state.set_state(ExamSession.selecting_course)
    await callback.message.edit_text(
        "Select a course to practice:",
        reply_markup=course_selection_keyboard(courses),
    )


@router.callback_query(F.data == "back_to_exams")
async def back_to_exams_handler(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Returns the user to the exam selection list after dismissing the locked screen.
    """
    if not callback.from_user or not callback.message:
        await callback.answer()
        return

    await callback.answer()

    user_data = await state.get_data()
    department_id = _study_department_id(user_data)

    if not department_id:
        await callback.message.edit_text(
            "⚠️ Could not find your department. Please use /start to set it up again."
        )
        return

    exams = await api_client.get(
        path=f"/api/questions/discovery/department/{department_id}/exams",
        telegram_id=callback.from_user.id,
    )

    if not exams:
        await callback.message.edit_text(
            "No exams found for your department. Please try again later."
        )
        return

    await state.set_state(ExamSession.selecting_exam)
    await state.update_data(available_exams=exams)
    await callback.message.edit_text(
        "Select an exam to start:",
        reply_markup=exam_selection_keyboard(exams),
    )


@router.callback_query(F.data.startswith("ex_"))
async def process_exam_selection(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Handles selection of a specific exam and starts the session.
    """
    if not callback.from_user or not callback.message:
        return

    # Always answer callback queries promptly to prevent Telegram timeout
    await callback.answer()

    # Parse callback data: "ex_{id}" (older buttons may still carry "_{year}_{semester}")
    exam_id = callback.data.split("_")[1] if callback.data.count("_") >= 1 else ""
    if not exam_id:
        return

    user_data = await state.get_data()
    department_id = _study_department_id(user_data)

    exam = next((e for e in user_data.get("available_exams") or [] if str(e.get("id")) == exam_id), None)
    if exam:
        label = f"{esc(exam.get('year'))} {esc(str(exam.get('semester') or '').title())} exam"
    else:
        label = "exam"
    await callback.message.edit_text(f"Starting {label}...")

    res = await api_client.post(
        path="/api/sessions/start",
        telegram_id=callback.from_user.id,
        payload={
            "mode": "exam",
            "department_id": department_id,
            "past_exam_id": exam_id,
        },
        response_model=SessionStartResponse,
    )

    if not res:
        await callback.message.answer(
            "Failed to start exam session. Please try again later.",
            reply_markup=main_menu_keyboard(),
        )
        return

    # Handle active session conflict (409)
    if isinstance(res, dict) and res.get("detail", {}).get("error", {}).get("code") == "active_session_exists":
        session_id = res["detail"]["error"]["session_id"]
        await callback.message.answer("You have an active session. Resuming...")
    else:
        # Successful new session
        session_id = res.session_id

    await state.update_data(session_id=session_id, mode="exam")
    await state.set_state(ExamSession.active)
    await send_question(callback.message, state, session_id, callback.from_user.id)


@router.callback_query(F.data.startswith("ans_"))
async def process_answer_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Processes user's answer to a question, validates qtoken, and displays feedback.
    """
    if not callback.message or not callback.from_user:
        await callback.answer("Error processing your answer.")
        return

    await callback.answer()  # Remove loading spinner instantly

    # Parse callback data: "ans_{choice}_{qtoken}"
    parts = callback.data.split("_", 2)
    if len(parts) != 3:
        await callback.message.answer(
            "Invalid answer format. Please try again.", reply_markup=main_menu_keyboard()
        )
        await state.clear()
        return

    _, choice, qtoken = parts
    user_data = await state.get_data()
    session_id = user_data.get("session_id")
    question_id = user_data.get("question_id") # Get from state
    is_practice = user_data.get("is_practice", False)
    stored_qtoken = user_data.get("qtoken")

    if not session_id or not question_id or stored_qtoken != qtoken:
        await callback.message.answer(
            "Session error or invalid question token. Please start a new session.",
            reply_markup=main_menu_keyboard(),
        )
        await state.clear()
        return

    answer_data = await api_client.post(
        path=f"/api/sessions/{session_id}/answer",
        telegram_id=callback.from_user.id,
        payload={"question_id": question_id, "answer": choice, "qtoken": qtoken},
        response_model=AnswerResponse,
    )


    is_review_trial = bool(session_id) and user_data.get("review_trial_session") == session_id

    if not answer_data:
        if is_review_trial and not user_data.get("review_trial_left"):
            # Free trial of Review My Mistakes: the free tries are used up
            await callback.message.answer(
                "🔒 <b>You've used your 3 free tries.</b>\n\n"
                "Upgrade to 💎 PRO to keep practising all your mistakes, "
                "with unlimited tries and AI explanations.",
                parse_mode="HTML",
                reply_markup=pro_plan_keyboard(),
            )
            return
        await callback.message.answer(
            "Failed to submit answer. Please try again.",
            reply_markup=main_menu_keyboard(),
        )
        return

    trial_note = ""
    if is_review_trial:
        left = max(0, (user_data.get("review_trial_left") or 0) - 1)
        await state.update_data(review_trial_left=left)
        trial_note = (
            f"\n\n🎁 <i>Free trial: {left} tr{'ies' if left != 1 else 'y'} left.</i>" if left
            else "\n\n🔒 <i>That was your last free try — upgrade to 💎 PRO to keep going.</i>"
        )

    # Get the stored options list to display which one was selected
    question_options = user_data.get("question_options", [])
    choice_index = ord(choice) - 65  # 'A' -> 0, 'B' -> 1, etc.
    selected_text = question_options[choice_index] if choice_index < len(question_options) else choice

    divider = "━" * 30

    if is_practice:
        if answer_data.is_correct:
            result_block = f"✅ <b>Correct!</b>\nYou chose <b>{esc(choice)})</b> {esc(selected_text)}"
        else:
            correct_letter = answer_data.correct_choice or "?"
            correct_index = ord(correct_letter) - 65 if len(correct_letter) == 1 else -1
            correct_text = question_options[correct_index] if 0 <= correct_index < len(question_options) else correct_letter
            result_block = (
                f"❌ <b>Incorrect</b>\n"
                f"You chose <b>{esc(choice)})</b> <s>{esc(selected_text)}</s>\n"
                f"Correct answer: <b>{esc(correct_letter)})</b> {esc(correct_text)}"
            )

        if answer_data.explanation:
            explanation_block = f"\n{divider}\n<b>Explanation</b>\n{esc(answer_data.explanation)}"
        else:
            explanation_block = ""
    else:
        result_block = f"Answer <b>{esc(choice)}</b> submitted."
        explanation_block = ""

    action_keyboard = session_action_keyboard(
        session_id=session_id,
        has_next_question=user_data.get("has_next", False),
        is_practice_mode=is_practice,
        question_id=question_id,
        qtoken=qtoken if is_practice else None,
        is_bookmarked=user_data.get("is_bookmarked", False),
        end_label="✅ Finish review" if user_data.get("review_session") == session_id else "End Session",
    )
    feedback_text = f"{divider}\n{result_block}{explanation_block}{trial_note}"

    # Reconstruct the full message to keep question context visible.
    # html_text keeps the original formatting and escapes the question text properly.
    original_text = callback.message.html_text or ""
    updated_text = f"{original_text}\n\n{feedback_text}"

    # Move to the next state first so the "Next" button works even if the edit below fails
    await state.set_state(ExamSession.active)

    if len(updated_text) <= MAX_MESSAGE_LENGTH:
        try:
            await callback.message.edit_text(updated_text, reply_markup=action_keyboard, parse_mode="HTML")
            return
        except TelegramBadRequest as e:
            logger.warning("Could not edit question with feedback, sending separately: %s", e)

    # Too long (or edit failed): remove the answer buttons and send feedback as a new message
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass
    await answer_long(callback.message, feedback_text, reply_markup=action_keyboard, parse_mode="HTML")


@router.callback_query(F.data.startswith("next_"))
async def next_question_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Handles request for the next question in a session.
    """
    if not callback.message or not callback.from_user:
        await callback.answer("Error processing request.")
        return

    await callback.answer()

    # Parse callback data: "next_{session_id}"
    parts = callback.data.split("_", 1)
    if len(parts) != 2:
        return
    session_id = parts[1]
    user_data = await state.get_data()
    current_session_id = user_data.get("session_id")

    if not current_session_id or current_session_id != session_id:
        await callback.message.answer(
            "Session error. Please start a new session.",
            reply_markup=main_menu_keyboard(),
        )
        await state.clear()
        return

    # Call backend to advance to next question
    next_question_status = await api_client.post(
        path=f"/api/sessions/{session_id}/next",
        telegram_id=callback.from_user.id,
        payload={},
    )

    if not next_question_status:
        await callback.message.answer(
            "Failed to get next question. Please try again.",
            reply_markup=main_menu_keyboard(),
        )
        return

    await send_question(callback.message, state, session_id, callback.from_user.id)


@router.callback_query(F.data.startswith("end_"))
async def end_session_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """
    Handles ending a session and displaying the final score.
    """
    if not callback.message or not callback.from_user:
        await callback.answer("Error processing request.")
        return

    await callback.answer()

    # Parse callback data: "end_{session_id}"
    parts = callback.data.split("_", 1)
    if len(parts) != 2:
        return
    session_id = parts[1]


    # Submit session to backend for final scoring
    submit_data = await api_client.post(
        path=f"/api/sessions/{session_id}/submit",
        telegram_id=callback.from_user.id,
        payload={},
        response_model=SessionSubmitResponse,
    )

    if not submit_data:
        await callback.message.answer(
            "Failed to finalize session. Please try again.",
            reply_markup=main_menu_keyboard(),
        )
        return

    # Check if we got an error dictionary (e.g. 409 Conflict) or a proper model instance
    if isinstance(submit_data, dict):
        # If it's a conflict detail
        if "error" in submit_data or "detail" in submit_data:
            detail = submit_data.get("detail", submit_data.get("error", {}))
            msg = detail.get("message") if isinstance(detail, dict) else str(detail)
            if "already_submitted" in str(detail):
                await callback.answer("Your results have already been saved.", show_alert=True)
                await callback.message.delete()
                await state.clear()
                return
            
            await callback.message.answer(f"Error finalizing session: {esc(msg)}")
            return
        
        # Fallback for raw dict access if validation was skipped
        score = submit_data.get("score", 0)
        total = submit_data.get("total_questions", 0)
        pct = submit_data.get("score_percent", 0.0)
        msg_text = submit_data.get("message", "Keep learning!")
    else:
        # Proper model instance access
        score = submit_data.score
        total = submit_data.total_questions
        pct = submit_data.score_percent
        msg_text = submit_data.message

    if pct >= 80:
        grade_label = "Excellent Performance"
    elif pct >= 60:
        grade_label = "Good Effort"
    elif pct >= 40:
        grade_label = "Needs Improvement"
    else:
        grade_label = "Review Recommended"

    divider = "━" * 30
    result_message = (
        f"<b>Session Summary</b>\n"
        f"{divider}\n\n"
        f"<b>{grade_label}</b>\n\n"
        f"Score: <b>{score} / {total}</b> ({pct:.1f}%)\n\n"
        f"{divider}\n"
        f"<i>{esc(msg_text)}</i>"
    )

    await callback.message.edit_text(
        result_message,
        parse_mode="HTML",
    )
    # Send a new message to show the main menu reply keyboard
    await callback.message.answer(
        "Use the menu below to start another session:",
        reply_markup=main_menu_keyboard(),
    )
    await state.clear()


@router.callback_query(F.data.startswith("bmk_"))
async def toggle_bookmark_callback(callback: CallbackQuery) -> None:
    """Handles the 'Save Question' button."""
    if not callback.from_user or not callback.message:
        return
        
    question_id = callback.data.split("_")[1]
    
    # Check if this was a remove action from the saved questions list
    # or a save action from practice mode
    current_keyboard = callback.message.reply_markup
    is_remove = False
    if current_keyboard and current_keyboard.inline_keyboard:
        for row in current_keyboard.inline_keyboard:
            for btn in row:
                if btn.callback_data == callback.data and "Remove" in btn.text:
                    is_remove = True
                    break
    
    # Show loading
    await callback.answer("Updating...", show_alert=False)
    
    response_data = await api_client.post(
        path=f"/api/bookmarks/{question_id}",
        telegram_id=callback.from_user.id,
        payload={}
    )
    
    import logging
    logger = logging.getLogger(__name__)

    if response_data and response_data.get("success"):
        message_text = response_data.get("message", "🔖 Question Bookmark Updated!")
        await callback.answer(message_text, show_alert=True)
        
        # Update the UI
        try:
            if is_remove:
                # If they clicked from the "Saved Questions" list, delete the message or show it's removed
                await callback.message.edit_text("🗑 <i>This saved question has been removed.</i>", parse_mode="HTML")
            else:
                # If they clicked from practice mode, change the button to a Star
                if current_keyboard and current_keyboard.inline_keyboard:
                    new_keyboard = []
                    for row in current_keyboard.inline_keyboard:
                        new_row = []
                        for btn in row:
                            if btn.callback_data == callback.data:
                                # Toggle the button text
                                new_text = "⭐️ Saved" if "Save" in btn.text else "🔖 Save Question"
                                new_row.append(InlineKeyboardButton(text=new_text, callback_data=btn.callback_data))
                            else:
                                new_row.append(btn)
                        new_keyboard.append(new_row)
                    
                    await callback.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=new_keyboard))
        except Exception as e:
            logger.error(f"Failed to update bookmark UI: {e}")
    else:
        await callback.answer("Failed to update bookmark. Try again.", show_alert=True)


@router.message(F.text == "📁 Saved Questions")
async def view_bookmarks_handler(message: Message, state: FSMContext) -> None:
    """Displays user's saved questions."""
    if not message.from_user:
        return
        
    thinking = await message.answer("<i>Loading your saved questions...</i>", parse_mode="HTML")
    
    # Get bookmarks from backend
    data = await api_client.get(
        path="/api/bookmarks",
        telegram_id=message.from_user.id
    )
    
    try:
        await thinking.delete()
    except:
        pass

    # Saved questions are kept per department; say which one is open now.
    dept_line = await _current_department_line(state)

    if not data or not data.get("items"):
        await message.answer(
            f"{dept_line}You don't have any saved questions yet.\n\n"
            "While in <b>Practice Mode</b>, tap <b>🔖 Save Question</b> to bookmark difficult questions here for later review!",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard()
        )
        return
        
    items = data.get("items", [])
    
    # Format bookmarks nicely (send a few as rich text, limit to 5 per message to avoid floods)
    await message.answer(f"{dept_line}📁 <b>Your Saved Questions</b> ({len(items)} total)\n\n<i>Here are your most recently saved questions. Review them carefully!</i>", parse_mode="HTML")
    
    from aiogram.utils.keyboard import InlineKeyboardBuilder
    
    for i, item in enumerate(items[:5]): # Show up to 5 latest
        prompt = item.get("prompt", "Question text unavailable")
        correct = item.get("correct_choice")
        
        # Build block
        block = f"<b>Q:</b> {esc(prompt)}\n\n"
        if item.get("choice_a"): block += f"A) {esc(item['choice_a'])}\n"
        if item.get("choice_b"): block += f"B) {esc(item['choice_b'])}\n"
        if item.get("choice_c"): block += f"C) {esc(item['choice_c'])}\n"
        if item.get("choice_d"): block += f"D) {esc(item['choice_d'])}\n"
        
        block += f"\n🏆 <b>Correct Answer:</b> {esc(correct)}"
        
        builder = InlineKeyboardBuilder()
        builder.button(text="❌ Remove Bookmark", callback_data=f"bmk_{item['question_id']}")
        
        await answer_long(message, block, parse_mode="HTML", reply_markup=builder.as_markup())
        
    if len(items) > 5:
        await message.answer(f"<i>...and {len(items)-5} more. Unsave older ones to see them here!</i>", parse_mode="HTML")


# Text message handler during course selection
@router.message(ExamSession.selecting_course)
async def handle_text_during_course_selection(message: Message, state: FSMContext) -> None:
    """Shows error when user types text instead of selecting course, re-displays buttons."""
    if not message.from_user:
        return

    # If the user clicks a main menu navigation button while selecting course, exit state and route
    if _is_nav_or_cmd(message.text):
        await state.set_state(None)
        await _route_nav_command(message, state)
        return

    user_data = await state.get_data()
    courses = user_data.get("available_courses")
    department_id = _study_department_id(user_data)

    if not courses and department_id:
        courses = await api_client.get(
            path=f"/api/questions/discovery/courses?department_id={department_id}",
            telegram_id=message.from_user.id,
        )
        if courses:
            await state.update_data(available_courses=courses)

    if courses:
        from bot.keyboards.inline import course_selection_keyboard
        await message.answer(
            "⚠️ <b>Invalid Input! Please use the buttons below.</b>\n\n"
            "Do not type text — tap your course name from the options below:",
            parse_mode="HTML",
        )
        await message.answer(
            "Select a course to practice:",
            reply_markup=course_selection_keyboard(courses),
        )
    else:
        await message.answer(
            "⚠️ <b>Please use the buttons provided in the menu.</b>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )


# Text message handler during exam selection
@router.message(ExamSession.selecting_exam)
async def handle_text_during_exam_selection(message: Message, state: FSMContext) -> None:
    """Shows error when user types text instead of selecting exam, re-displays buttons."""
    if not message.from_user:
        return

    # If the user clicks a main menu navigation button while selecting exam, exit state and route
    if _is_nav_or_cmd(message.text):
        await state.set_state(None)
        await _route_nav_command(message, state)
        return

    user_data = await state.get_data()
    exams = user_data.get("available_exams")
    department_id = _study_department_id(user_data)

    if not exams and department_id:
        exams = await api_client.get(
            path=f"/api/questions/discovery/department/{department_id}/exams",
            telegram_id=message.from_user.id,
        )
        if exams:
            await state.update_data(available_exams=exams)

    if exams:
        from bot.keyboards.inline import exam_selection_keyboard
        await message.answer(
            "⚠️ <b>Invalid Input! Please use the buttons below.</b>\n\n"
            "Do not type text — tap your exam year/semester from the options below:",
            parse_mode="HTML",
        )
        await message.answer(
            "Select an exam to start:",
            reply_markup=exam_selection_keyboard(exams),
        )
    else:
        await message.answer(
            "⚠️ <b>Please use the buttons provided in the menu.</b>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )


# Every main menu button (so new buttons are never missed) plus exit words.
MAIN_MENU_NAVIGATION_TEXTS = set(MAIN_MENU_TEXTS) | {
    "End Chat",
    "End Session",
    "Stop",
    "Cancel",
    "Quit",
}


def _is_nav_or_cmd(text: str | None) -> bool:
    if not text:
        return False
    t = text.strip()
    return t.startswith("/") or t in MAIN_MENU_NAVIGATION_TEXTS


async def _route_nav_command(message: Message, state: FSMContext) -> None:
    text = message.text.strip() if message.text else ""
    if text in {"/cancel", "End Session", "Stop", "Cancel", "Quit"}:
        await message.answer(
            "Session ended. Returning to main menu.",
            reply_markup=main_menu_keyboard(),
        )
        return

    if text == "📊 My Progress":
        from bot.routers.progress import my_progress_handler
        await my_progress_handler(message, state)
        return
    elif text == "🧠 AI Tutor":
        from bot.routers.ai_tutor import ai_tutor_start_handler
        await ai_tutor_start_handler(message, state)
        return
    elif text == "📅 Study Plan":
        from bot.routers.ai_tutor import my_study_plan_handler
        await my_study_plan_handler(message, state)
        return
    elif text in {"📝 Exam Mode", "🎯 Practice Mode"}:
        from bot.routers.sessions import start_session_handler
        await start_session_handler(message, state)
        return
    elif text == "🔁 Most Repeated":
        from bot.routers.most_repeated import open_most_repeated
        await open_most_repeated(message, state)
        return
    elif text == "📁 Saved Questions":
        await view_bookmarks_handler(message, state)
        return
    elif text == "🤝 Invite Friends":
        from bot.routers.referral import referral_dashboard
        await referral_dashboard(message)
        return
    elif text == "⭐️ Upgrade to PRO":
        from bot.routers.payment import upgrade_to_pro_menu
        await upgrade_to_pro_menu(message, state)
        return
    elif text == "🎓 Dual Degree":
        from bot.routers.dual_degree import dual_degree_menu
        await dual_degree_menu(message, state)
        return
    elif text == "🔄 Switch Department":
        from bot.routers.dual_degree import switch_department_menu
        await switch_department_menu(message, state)
        return


# Text message handler during active exam/practice question
@router.message(ExamSession.waiting_for_answer)
@router.message(ExamSession.active)
@router.message(ExamSession.reviewing)
async def handle_text_during_exam(message: Message, state: FSMContext) -> None:
    """Shows error when user types text instead of clicking buttons during exam/practice session."""
    if not message.from_user:
        return

    # Check if user sent a command (/cancel, /start, etc.) or tapped a Main Menu reply button
    if _is_nav_or_cmd(message.text):
        await state.set_state(None)  # Exit question state so navigation works smoothly
        await _route_nav_command(message, state)
        return

    user_data = await state.get_data()
    question = user_data.get("question")
    session_id = user_data.get("session_id")
    mode = user_data.get("mode", "exam")

    if question and session_id:
        from bot.routers.sessions import _format_question_message
        from bot.keyboards.inline import question_choices_keyboard

        q_id = getattr(question, "question_id", None) or (question.get("question_id") if isinstance(question, dict) else None)
        q_opts = getattr(question, "options", None) or (question.get("options") if isinstance(question, dict) else None)
        q_tok = getattr(question, "qtoken", None) or (question.get("qtoken") if isinstance(question, dict) else None)

        formatted_question = _format_question_message(question, mode)
        await message.answer(
            "⚠️ <b>Invalid Input! Please use the buttons below to answer.</b>\n\n"
            "Do not type your answer in chat — tap A, B, C, or D on the answer buttons:",
            parse_mode="HTML",
        )

        if q_id and q_opts and q_tok:
            kb = question_choices_keyboard(
                q_id, q_opts, q_tok, session_id=session_id, is_practice_mode=(mode == "practice")
            )
        else:
            kb = main_menu_keyboard()

        await message.answer(
            formatted_question,
            parse_mode="HTML",
            reply_markup=kb,
        )
    else:
        await message.answer(
            "⚠️ <b>Please use the buttons below to navigate.</b>",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )


