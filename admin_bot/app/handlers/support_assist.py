"""
The support account's chats, through Telegram Business: drafts for admins.

Three routers, because they are reached by different people:

* `business_router` takes the Business updates themselves -- a connection
  being made or changed, and every message in the support account's private
  chats. These come from customers, so it sits outside the admin router: its
  access check would answer a customer «Доступ запрещен».
* `router` takes what admins do -- the buttons on a card, a reply to a card,
  and customers' messages an admin forwards from the support account when it
  has no Premium (and so no Business) -- and is included under the admin
  router, so only an admin gets to draft for or send to a customer.
* `support_account_router` lets the support account itself do the one thing
  it needs without being an admin: forward its customers' messages (only it
  has those chats) and press the buttons on the cards that come back to it.
  It sits before the admin router, whose access check would otherwise answer
  «Доступ запрещен».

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
support_account_router = Router(name="support_assist_account")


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
    admin_chat = assist.forward_admin_chat(key)
    if not lines or lines[-1].who != "client" or customer is None:
        if admin_chat is not None and lines and lines[-1].who == "support":
            # The admin forwarded a stretch that ends with the support account's
            # own answer: say why no draft is coming rather than stay silent.
            await bot.send_message(admin_chat, "ℹ️ Последнее пересланное сообщение — ответ поддержки, черновик не нужен.")
        return
    facts = await assist.customer_facts(customer.id)
    pending = assist.Pending(
        id=assist.new_draft_id(), key=key, customer=customer, reply="", note="", needs_reply=True,
        mode="forward" if admin_chat is not None else "business",
    )
    try:
        examples = await assist.similar_examples(lines)
        prompt = assist.build_prompt(assist.load_instructions(), facts, lines, previous, examples)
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
    # A forwarded conversation is one admin's: the draft goes back to them only.
    for chat_id in [admin_chat] if admin_chat is not None else settings.admin_ids:
        try:
            sent = await bot.send_message(chat_id, pending.card_html, reply_markup=keyboard, disable_web_page_preview=True)
            pending.cards.append((chat_id, sent.message_id))
        except Exception:
            logger.exception("Could not show a support draft to admin %s", chat_id)


async def _close(bot: Bot, pending: assist.Pending, status: str, footer: str, keyboard=None) -> None:
    """Take the buttons off every copy of the card and say what happened."""
    pending.status = status
    for chat_id, message_id in pending.cards:
        try:
            await bot.edit_message_text(
                text=pending.card_html + "\n\n" + footer,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=keyboard,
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
    footer = f"✅ Отправлено · {escape(admin_name)} · {time.strftime('%H:%M')}"
    await _record_sent(bot, pending, text, footer, edited=own and text != pending.reply)
    return None


async def _record_sent(bot: Bot, pending: assist.Pending, text: str, footer: str, edited: bool) -> None:
    """
    An answer went out: keep it as an example for the next drafts, remember it
    in the conversation, and close the card with «📌 В базу» on it.
    """
    lines = assist.conversations.lines(pending.key)
    pending.example_id = await assist.remember_answer(lines, pending.customer, text, edited)
    assist.conversations.add(pending.key, "support", text)
    if edited:
        shown = text if len(text) <= 300 else text[:300] + "…"
        footer += f"\n<blockquote>{escape(shown)}</blockquote>"
    keyboard = assist.pin_keyboard(pending.example_id) if pending.example_id else None
    await _close(bot, pending, "sent", footer, keyboard)


# -- what admins do with a card -----------------------------------------------


@router.callback_query(F.data.startswith(f"{assist.CALLBACK_PREFIX}:"))
async def on_card_button(callback: CallbackQuery, bot: Bot) -> None:
    parts = (callback.data or "").split(":")
    action, draft_id = (parts[1], parts[2]) if len(parts) == 3 else ("", "")
    if action == "pin":
        await _pin(callback, draft_id)
        return
    pending = assist.drafts.get(draft_id)
    if pending is None or pending.status != "open":
        await callback.answer("Этот черновик уже неактуален.", show_alert=True)
        return
    admin = callback.from_user.full_name if callback.from_user else "админ"

    if action == "send" and pending.mode == "business":
        problem = await send_reply(bot, pending, pending.reply, admin, own=False)
        await callback.answer(problem or "Отправлено", show_alert=bool(problem))
    elif action == "done" and pending.mode == "forward":
        # The admin sent it themselves from the support account; remember it as
        # said, so the next forwarded message is answered in its light.
        await _record_sent(bot, pending, pending.reply, f"✅ Отправлено из аккаунта поддержки · {escape(admin)}", edited=False)
        await callback.answer("Отмечено")
    elif action == "skip":
        await _close(bot, pending, "skipped", f"✖️ Без ответа · {escape(admin)}")
        await callback.answer("Ок, не отвечаем")
    elif action == "again":
        await callback.answer("Пишу другой вариант…")
        await _close(bot, pending, "replaced", f"🔄 {escape(admin)} попросил другой вариант.")
        await draft_for(bot, pending.key, previous=pending.reply)
    else:
        await callback.answer()


async def _pin(callback: CallbackQuery, example_id: str) -> None:
    """«📌 В базу»: this answer is the way to answer such a question."""
    if not example_id.isdigit() or not await assist.pin_example(int(example_id)):
        await callback.answer("Этого ответа в базе уже нет.", show_alert=True)
        return
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            pass
    await callback.answer("📌 Ответ отмечен как эталон")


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
    if pending.mode == "forward":
        # The bot cannot write from the support account: this is what the admin
        # sent there instead of the draft. Kept as a correction.
        await _record_sent(
            bot, pending, message.text, f"✅ Отправлен свой вариант · {escape(admin)}",
            edited=message.text != pending.reply,
        )
        await message.reply("✅ Запомнил ваш вариант ответа.")
        return
    problem = await send_reply(bot, pending, message.text, admin, own=True)
    await message.reply(f"⚠️ {escape(problem)}" if problem else "✅ Отправлено клиенту.")


# -- forwarded from the support account (no Premium, no Business) -------------


class ForwardedFromPerson(BaseFilter):
    """A message an admin forwarded from a person's chat, while drafts are on."""

    async def __call__(self, message: Message) -> bool | dict:
        if not settings.support_assist_enabled:
            return False
        origin = message.forward_origin
        if origin is None:
            return False
        if origin.type == "user":
            return {"origin_user": origin.sender_user, "origin_name": origin.sender_user.full_name}
        if origin.type == "hidden_user":
            return {"origin_user": None, "origin_name": origin.sender_user_name}
        return False  # a channel or a group: not a customer


@router.message(ForwardedFromPerson())
async def on_forward(message: Message, bot: Bot, origin_user, origin_name: str) -> None:
    admin_chat = message.chat.id
    text = assist.describe(message)
    now = time.time()

    if origin_user is not None and assist.is_support_owner(origin_user):
        # The support account's own answer, forwarded along with the customer's
        # messages: it belongs to the conversation forwarded just before it.
        last = assist.conversations.last_forward.get(admin_chat)
        if last is None or now - last[1] > assist.HISTORY_TTL:
            await message.reply("Это сообщение самой поддержки. Перешлите сначала сообщение клиента.")
            return
        key = last[0]
        assist.conversations.add(key, "support", text, at=now)
        assist.conversations.last_forward[admin_chat] = (key, now)
        assist.debounce.schedule(key, assist.FORWARD_DEBOUNCE_SECONDS, lambda: draft_for(bot, key))
        return

    if origin_user is not None:
        customer = assist.Customer(id=origin_user.id, name=origin_user.full_name, username=origin_user.username or "")
    else:
        customer = assist.Customer(id=assist.hidden_id(origin_name), name=origin_name, username="")
    key = assist.forward_key(admin_chat, customer.id)
    assist.conversations.customers[key] = customer
    assist.conversations.add(key, "client", text, at=now)
    assist.conversations.last_forward[admin_chat] = (key, now)
    assist.debounce.schedule(key, assist.FORWARD_DEBOUNCE_SECONDS, lambda: draft_for(bot, key))


# -- the support account itself, without admin rights -------------------------


class FromSupportAccount(BaseFilter):
    """The sender is the support account (SUPPORT_ASSIST_OWNER) and drafts are on."""

    async def __call__(self, event) -> bool:
        return settings.support_assist_enabled and assist.is_support_owner(getattr(event, "from_user", None))


@support_account_router.message(FromSupportAccount(), ForwardedFromPerson())
async def on_forward_from_support_account(message: Message, bot: Bot, origin_user, origin_name: str) -> None:
    await on_forward(message, bot, origin_user, origin_name)


@support_account_router.callback_query(FromSupportAccount(), F.data.startswith(f"{assist.CALLBACK_PREFIX}:"))
async def on_card_button_from_support_account(callback: CallbackQuery, bot: Bot) -> None:
    """Only the buttons of the support account's own forward cards."""
    parts = (callback.data or "").split(":")
    card = callback.message
    if len(parts) == 3 and parts[1] == "pin":
        # «📌 В базу» on a card in its own chat with the bot.
        if card is not None and callback.from_user is not None and card.chat.id == callback.from_user.id:
            await _pin(callback, parts[2])
        else:
            await callback.answer("Недоступно.", show_alert=True)
        return
    pending = assist.drafts.get(parts[2]) if len(parts) == 3 else None
    own = (
        pending is not None
        and pending.mode == "forward"
        and card is not None
        and (card.chat.id, card.message_id) in pending.cards
    )
    if not own:
        await callback.answer("Недоступно.", show_alert=True)
        return
    await on_card_button(callback, bot)


@support_account_router.message(FromSupportAccount(), DraftCardReply(), F.text, ~F.text.startswith("/"))
async def on_card_reply_from_support_account(message: Message, bot: Bot, pending: assist.Pending) -> None:
    """Its own text instead of the draft, as a reply to a card in its own chat."""
    if pending.mode != "forward":
        return
    await on_card_reply(message, bot, pending)
