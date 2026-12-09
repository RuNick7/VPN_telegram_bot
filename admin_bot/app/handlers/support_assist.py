"""
The support account's chats, through Telegram Business: drafts for admins.

Two routers, because the two halves are reached by different people:

* `business_router` takes the Business updates themselves -- a connection
  being made or changed, and every message in the support account's private
  chats. These come from customers, so it sits outside the admin router: its
  access check would answer a customer «Доступ запрещен».
* `router` takes what admins do with a draft -- the buttons on its card and a
  reply to the card -- and is included under the admin router, so only an
  admin gets to send anything to a customer.

See app/services/support_assist.py for what is kept and why Codex.
"""

from __future__ import annotations

import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import BusinessConnection, CallbackQuery, Message

from app.config.settings import settings
from app.services import support_assist as assist
from app.services.support import escape

logger = logging.getLogger(__name__)

business_router = Router(name="support_assist_business")
router = Router(name="support_assist_admin")


async def _tell_admins(bot: Bot, text: str) -> None:
    for chat_id in settings.admin_ids:
        try:
            await bot.send_message(chat_id, text)
        except Exception:
            logger.exception("Could not tell admin %s about the support account", chat_id)


# -- Business updates ---------------------------------------------------------


@business_router.business_connection()
async def on_connection(connection: BusinessConnection, bot: Bot) -> None:
    info = assist.remember_connection(connection)
    who = escape(info.owner_name)
    if not info.trusted:
        logger.warning("Ignoring a business connection from %s (%s)", info.owner_name, info.owner_id)
        await _tell_admins(bot, f"⚠️ {who} подключил бота как чат-бота Telegram Business. Это не аккаунт поддержки — его сообщения бот не читает.")
        return
    if not info.enabled:
        await _tell_admins(bot, f"🔌 {who} отключил бота: черновиков ответов больше не будет.")
        return
    if not info.can_reply:
        await _tell_admins(bot, f"🤝 {who} подключил бота, но без права отвечать. Черновики будут, а кнопка «Отправить» — нет: включите «Отвечать на сообщения» в настройках чат-бота.")
        return
    await _tell_admins(bot, f"🤝 {who} подключил бота. Новые сообщения клиентов будут приходить сюда с черновиком ответа.")


@business_router.business_message()
async def on_business_message(message: Message, bot: Bot) -> None:
    connection = await assist.get_connection(bot, message.business_connection_id)
    if connection is None or not connection.trusted or not connection.enabled:
        return
    key: assist.ChatKey = (connection.id, message.chat.id)
    text = assist.describe(message)
    sender = message.from_user
    if sender is not None and sender.id == connection.owner_id:
        # The operator answered from the account itself (or the bot did on
        # their behalf): whatever was being drafted for this chat is moot.
        assist.conversations.add(key, "support", text)
        assist.debounce.cancel(key)
        for pending in assist.drafts.open_for(key):
            await _close(bot, pending, "replaced", "↩️ Ответили прямо из аккаунта поддержки.")
        return
    if sender is not None:
        assist.conversations.customers[key] = assist.Customer(
            id=sender.id, name=sender.full_name, username=sender.username or ""
        )
    assist.conversations.add(key, "client", text)
    assist.debounce.schedule(key, settings.support_assist_debounce_seconds, lambda: draft_for(bot, key))


# -- drafting ---------------------------------------------------------------


async def draft_for(bot: Bot, key: assist.ChatKey, previous: str = "") -> None:
    lines = assist.conversations.lines(key)
    customer = assist.conversations.customers.get(key)
    if not lines or lines[-1].who != "client" or customer is None:
        return
    facts = await assist.customer_facts(customer.id)
    pending = assist.Pending(
        id=assist.new_draft_id(), key=key, customer=customer, reply="", note="", needs_reply=True
    )
    try:
        prompt = assist.build_prompt(assist.load_instructions(), facts, lines, previous)
        draft = await assist.ask_codex(prompt)
        pending.reply, pending.note, pending.needs_reply = draft.reply, draft.note, draft.needs_reply
    except assist.DraftError as exc:
        pending.error = str(exc)
    except Exception as exc:
        logger.exception("Support draft for %s failed", key)
        pending.error = f"ошибка: {type(exc).__name__}"

    # A newer draft for the same chat makes the older ones stale.
    for older in assist.drafts.open_for(key):
        await _close(bot, older, "replaced", "↩️ Клиент написал ещё — смотрите новый черновик.")

    assist.drafts.add(pending)
    pending.card_html = assist.card_html(pending, lines, facts)
    keyboard = assist.card_keyboard(pending)
    for chat_id in settings.admin_ids:
        try:
            sent = await bot.send_message(chat_id, pending.card_html, reply_markup=keyboard, disable_web_page_preview=True)
            pending.cards.append((chat_id, sent.message_id))
        except Exception:
            logger.exception("Could not show a support draft to admin %s", chat_id)


async def _close(bot: Bot, pending: assist.Pending, status: str, footer: str) -> None:
    """Take the buttons off every copy of the card and say what happened."""
    pending.status = status
    for chat_id, message_id in pending.cards:
        try:
            await bot.edit_message_text(
                text=pending.card_html + "\n\n" + footer,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=None,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest:
            pass  # deleted by the admin, or identical already
        except Exception:
            logger.exception("Could not update a support draft card in %s", chat_id)


async def send_reply(bot: Bot, pending: assist.Pending, text: str, admin_name: str, own: bool) -> str | None:
    """Send `text` to the customer from the support account. Returns why not, or None."""
    connection = assist.connections.get(pending.key[0])
    if connection is None or not connection.enabled:
        return "Аккаунт поддержки отключил бота."
    if not connection.can_reply:
        return "У бота нет права отвечать: включите его в настройках чат-бота аккаунта поддержки."
    try:
        await bot.send_message(
            chat_id=pending.key[1],
            text=text,
            business_connection_id=connection.id,
            parse_mode=None,
        )
    except TelegramBadRequest as exc:
        logger.warning("Support reply to %s refused: %s", pending.key, exc)
        return f"Telegram не принял ответ: {exc.message}"
    assist.conversations.add(pending.key, "support", text)
    stamp = time.strftime("%H:%M")
    footer = f"✅ Отправлено · {escape(admin_name)} · {stamp}"
    if own:
        shown = text if len(text) <= 300 else text[:300] + "…"
        footer += f"\n<blockquote>{escape(shown)}</blockquote>"
    await _close(bot, pending, "sent", footer)
    return None


# -- what admins do with a card -----------------------------------------------


@router.callback_query(F.data.startswith(f"{assist.CALLBACK_PREFIX}:"))
async def on_card_button(callback: CallbackQuery, bot: Bot) -> None:
    parts = (callback.data or "").split(":")
    action, draft_id = (parts[1], parts[2]) if len(parts) == 3 else ("", "")
    pending = assist.drafts.get(draft_id)
    if pending is None or pending.status != "open":
        await callback.answer("Этот черновик уже неактуален.", show_alert=True)
        return
    admin = callback.from_user.full_name if callback.from_user else "админ"

    if action == "send":
        problem = await send_reply(bot, pending, pending.reply, admin, own=False)
        await callback.answer(problem or "Отправлено", show_alert=bool(problem))
    elif action == "skip":
        await _close(bot, pending, "skipped", f"✖️ Без ответа · {escape(admin)}")
        await callback.answer("Ок, не отвечаем")
    elif action == "again":
        await callback.answer("Пишу другой вариант…")
        await _close(bot, pending, "replaced", f"🔄 {escape(admin)} попросил другой вариант.")
        await draft_for(bot, pending.key, previous=pending.reply)
    else:
        await callback.answer()


class DraftCardReply(BaseFilter):
    """A reply to a draft card that is still open. Hands the draft over."""

    async def __call__(self, message: Message) -> bool | dict:
        replied = message.reply_to_message
        if replied is None:
            return False
        pending = assist.drafts.by_card(message.chat.id, replied.message_id)
        if pending is None or pending.status != "open":
            return False
        return {"pending": pending}


@router.message(DraftCardReply(), F.text, ~F.text.startswith("/"))
async def on_card_reply(message: Message, bot: Bot, pending: assist.Pending) -> None:
    admin = message.from_user.full_name if message.from_user else "админ"
    problem = await send_reply(bot, pending, message.text, admin, own=True)
    await message.reply(f"⚠️ {escape(problem)}" if problem else "✅ Отправлено клиенту.")
