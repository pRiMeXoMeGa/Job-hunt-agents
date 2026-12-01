"""Telegram adapter (python-telegram-bot v21+).

* polling mode (default): your computer asks Telegram for updates, so no public URL is needed
* webhook mode: for cloud hosting with a public HTTPS address
Only user ids listed in TELEGRAM_ALLOWED_USER_IDS are served; everyone else is ignored.
"""
from __future__ import annotations

import html
import logging
import re
from typing import TYPE_CHECKING

from app.db.store import User
from app.models.messages import Attachment, InboundMessage, OutboundMessage

if TYPE_CHECKING:  # pragma: no cover
    from app.orchestrator.orchestrator import Orchestrator

log = logging.getLogger(__name__)

MAX_TEXT = 4000
MAX_FILE_BYTES = 10 * 1024 * 1024


def to_telegram_html(text: str) -> str:
    """Escape everything, then turn *bold* markers into <b>bold</b>."""
    escaped = html.escape(text, quote=False)
    return re.sub(r"\*([^*\n]{1,200})\*", r"<b>\1</b>", escaped)


def chunk(text: str, size: int = MAX_TEXT) -> list[str]:
    if len(text) <= size:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > size:  # a single very long line
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:size])
            line = line[size:]
        if len(current) + len(line) + 1 > size:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


class TelegramChannel:
    def __init__(self, token: str, allowed_user_ids: list[str]) -> None:
        from telegram.ext import Application

        self.allowed = {str(u) for u in allowed_user_ids}
        self.app = Application.builder().token(token).concurrent_updates(False).build()
        self.orchestrator: "Orchestrator | None" = None

    # Sender protocol --------------------------------------------------------
    async def send(self, user: User, msg: OutboundMessage) -> None:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        markup = None
        if msg.buttons:
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton(b.label, callback_data=b.data[:64]) for b in row] for row in msg.buttons]
            )
        pieces = chunk(msg.text)
        for i, piece in enumerate(pieces):
            last = i == len(pieces) - 1
            await self.app.bot.send_message(
                chat_id=int(user["external_id"]),
                text=to_telegram_html(piece),
                parse_mode="HTML",
                reply_markup=markup if last else None,
                disable_web_page_preview=True,
            )

    # Inbound ----------------------------------------------------------------
    def _allowed(self, user_id: int | None) -> bool:
        ok = user_id is not None and str(user_id) in self.allowed
        if not ok:
            log.warning("Ignoring message from non-allowlisted Telegram user %s", user_id)
        return ok

    async def _on_message(self, update, context) -> None:
        message = update.effective_message
        tg_user = update.effective_user
        if message is None or not self._allowed(tg_user.id if tg_user else None):
            return
        attachments = []
        if message.document:
            doc = message.document
            if doc.file_size and doc.file_size > MAX_FILE_BYTES:
                await message.reply_text("That file is larger than 10 MB. Please send a smaller resume.")
                return
            tg_file = await context.bot.get_file(doc.file_id)
            data = bytes(await tg_file.download_as_bytearray())
            attachments.append(Attachment(file_name=doc.file_name or "resume", mime_type=doc.mime_type, data=data))
        inbound = InboundMessage(
            channel="telegram", external_user_id=str(tg_user.id),
            text=message.text or message.caption or "", attachments=attachments,
        )
        await self.orchestrator.handle(inbound)

    async def _on_button(self, update, context) -> None:
        query = update.callback_query
        tg_user = update.effective_user
        if query is None or not self._allowed(tg_user.id if tg_user else None):
            return
        await query.answer()
        try:
            await query.edit_message_reply_markup(reply_markup=None)  # buttons are one-shot
        except Exception:  # message too old, already edited, etc.
            pass
        inbound = InboundMessage(channel="telegram", external_user_id=str(tg_user.id), callback_data=query.data or "")
        await self.orchestrator.handle(inbound)

    def register(self, orchestrator: "Orchestrator") -> None:
        from telegram.ext import CallbackQueryHandler, MessageHandler, filters

        self.orchestrator = orchestrator
        self.app.add_handler(CallbackQueryHandler(self._on_button))
        self.app.add_handler(MessageHandler(filters.TEXT | filters.Document.ALL | filters.COMMAND, self._on_message))
