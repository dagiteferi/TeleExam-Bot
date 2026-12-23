from typing import Optional
import logging
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, CopyTextButton
import aiohttp

from bot.config import settings
from bot.services.api_client import api_client, UserBannedError
from bot.states.session_states import Payment
from bot.keyboards.reply import MenuState, main_menu_keyboard
from bot.utils.text import esc

logger = logging.getLogger(__name__)

router = Router()


# ── Shared helper ─────────────────────────────────────────────────────────────

MOST_REPEATED_KIND = "most_repeated"   # the Most Repeated add-on (PRO students only)
PROMO_OFFER_KIND = "promo_offer"       # a promo link's offer: PRO + Most Repeated for one price


async def _send_payment_info(target, telegram_id: int, kind: str = "pro", price: Optional[int] = None,
                             state: Optional[FSMContext] = None) -> None:
    """
    Sends bank payment info to `target` (a Message object).
    Falls back to a contact support link if no banks are configured.
    `price` is only needed for the Most Repeated add-on, whose price the admin sets in the backend.
    """
    if kind in ("pro", PROMO_OFFER_KIND):
        # An old menu or inline button can still offer PRO to someone who already has it.
        profile = await api_client.get(path="/api/users/me", telegram_id=telegram_id)
        if profile and (profile.get("is_pro") or profile.get("is_full_access")):
            await target.answer(
                "✅ You are already <b>PRO</b> — all features are unlocked.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(MenuState.from_profile(profile)),
            )
            return
        # A student who joined through a promo link pays its offer instead of the normal PRO price.
        offer_price = (profile or {}).get("promo_offer_price_birr")
        if offer_price:
            kind, price = PROMO_OFFER_KIND, offer_price
            if state:
                await state.update_data(payment_kind=PROMO_OFFER_KIND)
        elif kind == PROMO_OFFER_KIND:
            if state:
                await state.update_data(payment_kind="pro")
            kind, price = "pro", None
            await target.answer("ℹ️ The special offer is not available for your account, so here is the normal PRO plan.")

    is_dual = kind == "dual_department"
    is_repeated = kind == MOST_REPEATED_KIND
    is_offer = kind == PROMO_OFFER_KIND
    if price is None:
        price = settings.DUAL_DEPT_PRICE_BIRR if is_dual else settings.PRO_PRICE_BIRR

    banks = await api_client.get(
        path="/api/payments/banks",
        telegram_id=telegram_id,
    )

    if not banks:
        # Fetch the configurable support contact so the user can still reach us
        app_settings = await api_client.get_app_settings()
        from bot.keyboards.inline import format_telegram_url
        contact_url = format_telegram_url(app_settings.get("support_contact_url"))
        logger.warning("No bank accounts configured; redirecting user to contact support")
        await target.answer(
            "⚠️ <b>Online payment is not yet configured.</b>\n\n"
            f"{'Dual department' if is_dual else 'Most Repeated' if is_repeated else 'PRO + Most Repeated' if is_offer else 'PRO'} costs <b>{price} Birr</b>. "
            "Please contact our support team directly to arrange your PRO upgrade.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📞 Contact Support", url=contact_url)],
            ]),
        )
        return

    if is_offer:
        banks_text = "🎁 <b>Your Special Offer: PRO + Most Repeated</b>\n"
        banks_text += "━━━━━━━━━━━━━━━━━━\n"
        banks_text += f"💰 <b>Price: {price} Birr</b> (instead of {settings.PRO_PRICE_BIRR} Birr for PRO alone):\n"
        banks_text += "• Unlimited AI Tutor explanations and follow-ups\n"
        banks_text += "• All past exams, practice courses and AI study plans\n"
        banks_text += "• Every Most Repeated topic of your courses\n\n"
    elif is_repeated:
        banks_text = "🔁 <b>Unlock every Most Repeated topic</b>\n"
        banks_text += "━━━━━━━━━━━━━━━━━━\n"
        banks_text += (
            f"💰 <b>Price: {price} Birr</b> — "
            "Every repeated topic of every course in your department opens for you, "
            "for as long as you are PRO.\n\n"
        )
    elif is_dual:
        banks_text = "🎓 <b>Unlock your second department</b>\n"
        banks_text += "━━━━━━━━━━━━━━━━━━\n"
        banks_text += (
            f"💰 <b>Price: {price} Birr</b> — "
            "This unlocks all exams and practice courses in your second department.\n\n"
        )
    else:
        banks_text = "⭐️ <b>Upgrade to TeleExam AI PRO</b>\n"
        banks_text += "━━━━━━━━━━━━━━━━━━\n"
        banks_text += f"💰 <b>Price: {price} Birr</b> — unlocks all features:\n"
        banks_text += "• Unlimited AI Tutor explanations and follow-ups\n"
        banks_text += "• All past exams and practice courses\n"
        banks_text += "• Personalized AI study plans\n\n"
    banks_text += "<b>💳 Payment Instructions:</b>\n"
    banks_text += f"Transfer <b>{price} Birr</b> to any bank below, then send a screenshot of the receipt.\n\n"

    for bank in banks:
        banks_text += f"🏦 <b>{esc(bank.get('bank_name'))}</b>\n"
        banks_text += f"👤 <b>Account Name:</b> {esc(bank.get('account_name'))}\n"
        banks_text += f"🔢 <b>Account Number:</b> <code>{esc(bank.get('account_number'))}</code>\n\n"

    banks_text += "━━━━━━━━━━━━━━━━━━\n"
    banks_text += "Tap 📋 to copy an account number, then upload your screenshot below."

    # One copy button per bank; Telegram copies the number on the user's device, no callback.
    buttons = [
        [InlineKeyboardButton(
            text=f"📋 Copy {bank.get('bank_name') or 'account'} number",
            copy_text=CopyTextButton(text=str(bank["account_number"])),
        )]
        for bank in banks
        if bank.get("account_number")
    ]
    buttons.append(
        [InlineKeyboardButton(text="📸 Upload Receipt Screenshot", callback_data="upload_payment_screenshot")]
    )
    keyboard = InlineKeyboardMarkup(inline_keyboard=buttons)
    await target.answer(banks_text, parse_mode="HTML", reply_markup=keyboard)


# ── Handlers ──────────────────────────────────────────────────────────────────

@router.callback_query(F.data == "buy_pro")
async def buy_pro_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Handles the 'Upgrade to PRO' inline button — routes to payment flow."""
    await callback.answer()
    if not callback.from_user:
        return
    await state.update_data(payment_kind="pro")
    await _send_payment_info(callback.message, callback.from_user.id, state=state)


@router.callback_query(F.data == "pay_promo")
async def pay_promo_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """The 'Get the offer' button in the promo welcome message."""
    await callback.answer()
    if not callback.from_user:
        return
    await state.update_data(payment_kind=PROMO_OFFER_KIND)
    await _send_payment_info(callback.message, callback.from_user.id, kind=PROMO_OFFER_KIND, state=state)


@router.callback_query(F.data == "pay_dual")
async def pay_dual_callback(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if not callback.from_user:
        return
    await state.update_data(payment_kind="dual_department")
    await _send_payment_info(callback.message, callback.from_user.id, kind="dual_department")


@router.message(F.text == "⭐️ Upgrade to PRO")
async def upgrade_to_pro_menu(message: Message, state: FSMContext) -> None:
    if not message.from_user:
        return

    await state.update_data(payment_kind="pro")
    await _send_payment_info(message, message.from_user.id, state=state)


# Receipts bigger than this are refused before download (the backend enforces the same cap).
MAX_RECEIPT_BYTES = 5 * 1024 * 1024
# Uploading goes Telegram -> bot -> backend -> Supabase; the default 15 s is too short on a slow day.
UPLOAD_TIMEOUT_SECONDS = 60


async def _ask_for_receipt_photo(message: Message, state: FSMContext, intro: str = "") -> None:
    await state.set_state(Payment.uploading_screenshot)
    await message.answer(
        f"{intro}"
        "📸 <b>Upload Screenshot</b>\n\n"
        "Please send the photo/screenshot of your payment transfer now.\n\n"
        "<i>To cancel, send /cancel or pick a menu option.</i>",
        parse_mode="HTML",
    )


def _submitted_at(pending: dict) -> str:
    """'Nov 28, 18:15' in Ethiopian time (UTC+3), from the request's created_at."""
    try:
        created = datetime.fromisoformat(str(pending.get("created_at")).replace("Z", "+00:00"))
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return created.astimezone(timezone(timedelta(hours=3))).strftime("%b %d, %H:%M")
    except (TypeError, ValueError):
        return "earlier"


async def _show_pending_notice(message: Message, pending: dict) -> None:
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Cancel it & send a new receipt", callback_data=f"pay_cancel:{pending['id']}")],
        [InlineKeyboardButton(text="⏳ Keep waiting", callback_data="pay_keep_waiting")],
    ])
    await message.answer(
        "⏳ <b>Your previous payment is still being reviewed</b>\n\n"
        f"We received your receipt on <b>{_submitted_at(pending)}</b> and an admin will check it soon. "
        "You'll get a message here as soon as it is approved.\n\n"
        "If you sent the wrong screenshot, you can cancel it and send a new one.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


@router.callback_query(F.data == "upload_payment_screenshot")
async def start_upload_screenshot(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if not callback.from_user:
        return
    payment_kind = (await state.get_data()).get("payment_kind") or "pro"

    # Ask the backend first so nothing is uploaded when it would be refused anyway.
    check = await api_client.post(
        path="/api/payments/check",
        telegram_id=callback.from_user.id,
        payload={"kind": payment_kind},
    )
    status = (check or {}).get("status")

    if status == "ok":
        await _ask_for_receipt_photo(callback.message, state)
    elif status == "pending_exists" and check.get("pending"):
        await state.set_state(None)
        await _show_pending_notice(callback.message, check["pending"])
    elif status in ("limit_reached", "not_allowed"):
        await state.set_state(None)
        await callback.message.answer(
            f"⚠️ {esc(check.get('message') or 'You cannot upload a receipt right now.')}",
            parse_mode="HTML",
            reply_markup=main_menu_keyboard(),
        )
    else:
        await callback.message.answer(
            "❌ We couldn't start the upload right now. Please try again in a moment.",
            reply_markup=main_menu_keyboard(),
        )


@router.callback_query(F.data.startswith("pay_cancel:"))
async def cancel_pending_and_reupload(callback: CallbackQuery, state: FSMContext) -> None:
    await callback.answer()
    if not callback.from_user:
        return
    request_id = callback.data.split(":", 1)[1]
    res = await api_client.post(
        path=f"/api/payments/requests/{request_id}/cancel",
        telegram_id=callback.from_user.id,
        payload={},
    )
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if not res:
        # Already approved / rejected meanwhile, or a backend error
        await callback.message.answer(
            "⚠️ This payment can no longer be cancelled — it may already have been reviewed. "
            "Check your messages for the admin's decision.",
            reply_markup=main_menu_keyboard(),
        )
        return
    if res.get("kind"):
        await state.update_data(payment_kind=res["kind"])
    await _ask_for_receipt_photo(callback.message, state, intro="🗑 Your previous receipt was cancelled.\n\n")


@router.callback_query(F.data == "pay_keep_waiting")
async def keep_waiting(callback: CallbackQuery) -> None:
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.message.answer(
        "👍 No problem — we'll message you here as soon as your payment is reviewed.",
        reply_markup=main_menu_keyboard(),
    )


async def _receipt_reached_backend(telegram_id: int, payment_kind: str) -> bool:
    """After a failed/timed-out upload: did the backend save it anyway (pending, made in the last 5 min)?"""
    pending = await api_client.get(path="/api/payments/pending", telegram_id=telegram_id)
    if not pending:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    for req in pending:
        if req.get("kind") != payment_kind:
            continue
        try:
            created = datetime.fromisoformat(str(req.get("created_at")).replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if created >= cutoff:
            return True
    return False


@router.message(Payment.uploading_screenshot, F.photo)
async def process_screenshot_upload(message: Message, state: FSMContext) -> None:
    if not message.from_user or not message.photo:
        return

    # Get the highest resolution photo
    photo = message.photo[-1]
    bot = message.bot

    # Leave the upload state at once: extra photos (an album, repeated taps) must not start more uploads.
    await state.set_state(None)

    if photo.file_size and photo.file_size > MAX_RECEIPT_BYTES:
        await message.answer(
            "❌ That image is too large. Please send a normal screenshot of your receipt.",
            reply_markup=main_menu_keyboard(),
        )
        return

    await message.answer("⏳ Uploading your payment receipt, please wait...")

    try:
        # Download photo into memory
        file_io = BytesIO()
        await bot.download(photo, destination=file_io)
        file_bytes = file_io.getvalue()

        # Prepare form data
        form_data = aiohttp.FormData()
        user_data = await state.get_data()
        payment_kind = user_data.get("payment_kind") or "pro"
        form_data.add_field(
            name="file",
            value=file_bytes,
            filename=f"receipt_{message.from_user.id}.jpg",
            content_type="image/jpeg",
        )
        form_data.add_field(name="kind", value=payment_kind)

        res = await api_client.post_multipart(
            path="/api/payments/submit",
            telegram_id=message.from_user.id,
            form_data=form_data,
            timeout=UPLOAD_TIMEOUT_SECONDS,
        )

        # A timeout doesn't mean it failed: the backend may have saved it. Never tell the user
        # to "try again" in that case, it is what used to create duplicate receipts.
        if not res and await _receipt_reached_backend(message.from_user.id, payment_kind):
            res = True

        if res:
            if payment_kind == PROMO_OFFER_KIND:
                success_text = (
                    "✅ <b>Payment Receipt Received!</b>\n\n"
                    "Thank you! Your special offer payment is now under admin review.\n"
                    "Once approved, your account becomes <b>PRO</b> and every Most Repeated topic opens."
                )
            elif payment_kind == MOST_REPEATED_KIND:
                success_text = (
                    "✅ <b>Payment Receipt Received!</b>\n\n"
                    "Thank you! Your Most Repeated payment is now under admin review.\n"
                    "Once approved, every repeated topic of your courses will open for you."
                )
            elif payment_kind == "dual_department":
                success_text = (
                    "✅ <b>Payment Receipt Received!</b>\n\n"
                    "Thank you! Your dual-department payment is now under admin review.\n"
                    "Once approved, your second department will be fully unlocked."
                )
            else:
                success_text = (
                    "✅ <b>Payment Receipt Received!</b>\n\n"
                    "Thank you! Your submission is now under admin review.\n"
                    "Once approved, your account will automatically be upgraded to <b>PRO</b>!"
                )
            await message.answer(
                success_text,
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
        else:
            await message.answer(
                "❌ <b>Upload Failed</b>\n\n"
                "There was an issue submitting your payment receipt. "
                "Please tap <b>📸 Upload Receipt Screenshot</b> again.",
                parse_mode="HTML",
                reply_markup=main_menu_keyboard(),
            )
    except UserBannedError:
        await state.set_state(None)
        raise
    except Exception as e:
        logger.exception("Error uploading payment screenshot:")
        await message.answer(
            "❌ An error occurred while processing your receipt. Please try again later.",
            reply_markup=main_menu_keyboard(),
        )
        await state.set_state(None)


@router.message(Payment.uploading_screenshot, F.document.mime_type.startswith("image/"))
async def reject_image_sent_as_file(message: Message) -> None:
    """An image sent with 'Send as file' arrives as a document; ask for a normal photo instead."""
    await message.answer(
        "⚠️ <b>Please don't send the image as a file</b>\n\n"
        "Send your receipt screenshot as a normal <b>photo</b>:\n"
        "tap 📎, choose <b>Gallery</b>, pick the screenshot and send it.\n"
        "Don't use <b>File</b> or <b>Send as file</b>.\n\n"
        "<i>To cancel, send /cancel or pick a menu option.</i>",
        parse_mode="HTML",
    )


@router.message(Payment.uploading_screenshot, F.document | F.video | F.animation | F.sticker | F.voice | F.audio)
async def reject_non_photo_upload(message: Message) -> None:
    """Receipts must be sent as a photo; PDFs and other files would otherwise be ignored silently."""
    await message.answer(
        "❌ <b>Only images are allowed</b>\n\n"
        "Please send your payment receipt as a <b>photo / screenshot</b>.\n"
        "PDFs and other files are not accepted.\n\n"
        "💡 If your bank gave you a PDF, take a screenshot of it and send that.\n\n"
        "<i>To cancel, send /cancel or pick a menu option.</i>",
        parse_mode="HTML",
    )


@router.message(Payment.uploading_screenshot, F.text == "/cancel")
async def cancel_upload(message: Message, state: FSMContext) -> None:
    await state.set_state(None)
    await message.answer("Cancelled payment upload.", reply_markup=main_menu_keyboard())


@router.message(F.photo)
async def handle_photo_outside_state(message: Message, state: FSMContext) -> None:
    """Catch photos sent outside the FSM payment state and guide the user."""
    current_state = await state.get_state()
    if current_state == Payment.uploading_screenshot:
        # Already handled by the handler above — shouldn't reach here
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📸 Start Payment Upload", callback_data="upload_payment_screenshot")],
    ])
    await message.answer(
        "📸 <b>Were you trying to submit a payment receipt?</b>\n\n"
        "Please click the button below to start the upload process properly.",
        parse_mode="HTML",
        reply_markup=keyboard,
    )

