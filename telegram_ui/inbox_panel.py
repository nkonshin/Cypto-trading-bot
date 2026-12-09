"""Входящие: пересланные админом сообщения → пачка → кнопка сессии Claude Code на Маке (inbox/, docs/inbox.md).

Только админ. Обработчик сообщений — в группе -1 (раньше общего текстового), молчит, пока идёт добавление
пользователя (`admin_action`). Пересланное — содержимое пачки, своё — указание (текст/голос) или содержимое
(фото/файлы). Карточка — через 2.5 с тишины; агент на Маке забирает очередь и пишет результат.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import Callable, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

from inbox import core
from inbox.core import Item
from inbox.store import Store

log = logging.getLogger("inbox_panel")
MAX_DOWNLOAD = 20 * 1024 * 1024        # Bot API отдаёт файлы до 20 МБ
MAC_FRESH = 90                         # с — агент на Маке «на связи»
CLEANUP_EVERY = 3600
EXT = {"photo": "jpg", "voice": "ogg", "video_note": "mp4", "video": "mp4", "audio": "mp3", "sticker": "webp"}
UNSUPPORTED = {"contact": "контакт", "location": "геолокация", "venue": "место", "poll": "опрос", "dice": "кубик",
               "game": "игра", "story": "история", "invoice": "счёт"}


def _markup(rows) -> Optional[InlineKeyboardMarkup]:
    if not rows:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def origin_name(origin) -> str:
    """Автор пересланного: пользователь, скрытый пользователь, чат или канал (с подписью автора)."""
    if origin is None:
        return ""
    user = getattr(origin, "sender_user", None)
    if user is not None:
        return getattr(user, "full_name", "") or getattr(user, "first_name", "") or "?"
    hidden = getattr(origin, "sender_user_name", None)
    if hidden:
        return hidden
    chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
    sign = getattr(origin, "author_signature", None)
    title = getattr(chat, "title", None) or getattr(chat, "username", None) or "?"
    return f"{title} ({sign})" if sign else title


def _safe(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip(" .")
    return name[:80] or "file"


class InboxPanel:
    def __init__(self, is_admin: Callable[[int], bool], store: Store, clock: Callable[[], float] = time.time):
        self.is_admin = is_admin
        self.store = store
        self.clock = clock
        self._cleaned = 0.0

    def handlers(self) -> list:
        """[(handler, group)]: сообщения — в группе -1, кнопки ^inbox: — в обычной."""
        kinds = (filters.TEXT | filters.PHOTO | filters.VOICE | filters.AUDIO | filters.VIDEO_NOTE | filters.VIDEO
                 | filters.Document.ALL | filters.Sticker.ALL | filters.FORWARDED)
        return [(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND & kinds, self.on_message), -1),
                (CallbackQueryHandler(self.on_callback, pattern=r"^inbox:"), 0)]

    def mac_online(self, now: Optional[float] = None) -> bool:
        return (now or self.clock()) - self.store.mac_seen() < MAC_FRESH

    # ---------- приём ----------
    async def on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        m = update.message
        if m is None or user is None or not self.is_admin(user.id):
            return
        if context.user_data.get("admin_action"):
            return                                          # идёт добавление пользователя — это его ввод
        chat_id = update.effective_chat.id
        now = self.clock()
        forwarded = getattr(m, "forward_origin", None) is not None
        b = self.store.open_bundle(chat_id)
        if (b is not None and b.status == "naming" and now - b.updated <= core.OPEN_IDLE and not forwarded
                and m.text):
            b = core.choose(self.store, b.id, name=m.text)
            text = self._queued_text(b, now)
            await m.reply_text(text)
            if b.card_msg_id:                                   # убрать кнопки «Без имени / Отмена» у карточки
                try:
                    await context.bot.edit_message_text(text, chat_id=chat_id, message_id=b.card_msg_id)
                except TelegramError:
                    pass
            return
        item, media = self._parse(m, forwarded)
        if item is None:
            return                                              # своё неподдерживаемое — пачку не заводим
        b = core.current_bundle(self.store, chat_id, now)
        if media is not None:
            await self._download(item, media, context.bot, b.id)
        core.add_message(self.store, chat_id, item, now, bid=b.id)

    def _parse(self, m, forwarded: bool):
        """(Item, вложение для скачивания | None); (None, None) — нечего добавлять."""
        origin = getattr(m, "forward_origin", None)
        date = origin.date.timestamp() if forwarded and getattr(origin, "date", None) else m.date.timestamp()
        item = Item(text=m.text or m.caption or "", from_name=origin_name(origin) if forwarded else "Никита",
                    date=date, forwarded=forwarded)
        if getattr(m, "photo", None):
            item.kind = "photo"
            return item, max(m.photo, key=lambda p: p.file_size or 0)
        for kind in ("voice", "audio", "video_note", "video", "document", "sticker"):
            obj = getattr(m, kind, None)
            if obj is not None:
                item.kind = kind
                return item, obj
        if item.text:
            return item, None
        if forwarded:                                           # контакт, геолокация, опрос… — не терять молча
            what = next((name for attr, name in UNSUPPORTED.items() if getattr(m, attr, None) is not None),
                        "неподдерживаемое сообщение")
            item.kind, item.note = "other", f"{what} — бот такое не пересылает, посмотри в Telegram"
            return item, None
        return None, None

    async def _download(self, item: Item, media, bot, bid: str) -> None:
        item.duration = int(getattr(media, "duration", 0) or 0)
        item.file_name = getattr(media, "file_name", None) or ""
        if item.kind == "sticker" and not item.text:
            item.text = getattr(media, "emoji", "") or ""
        size = getattr(media, "file_size", 0) or 0
        if size > MAX_DOWNLOAD:
            item.note = f"{size / 1048576:.0f} МБ — больше 20 МБ, бот скачать не может, перешли файл вручную"
            return
        d = self.store.files_dir(bid)
        n = len(os.listdir(d)) + 1
        ext = EXT.get(item.kind) or (os.path.splitext(item.file_name)[1].lstrip(".") or "bin")
        fname = f"{n:02d}_{_safe(item.file_name)}" if item.file_name else f"{n:02d}_{item.kind}.{ext}"
        try:
            f = await bot.get_file(media.file_id)
            await f.download_to_drive(os.path.join(d, fname))
            item.file = f"files/{fname}"
        except TelegramError as e:
            log.warning("скачивание %s: %r", item.kind, e)
            item.note = f"не скачался: {e}"

    # ---------- карточки и результаты ----------
    async def tick(self, bot, now: Optional[float] = None) -> None:
        now = now or self.clock()
        sessions = self.store.sessions()
        online = self.mac_online(now)
        for b in core.due_cards(self.store, now):
            try:
                await self._send_card(bot, b, sessions, online, now)
            except Exception:
                log.exception("карточка %s", b.id)             # одна сломанная карточка не держит остальные
        for res in self.store.results():
            try:
                await self._apply(bot, res, sessions)
            except Exception:
                log.exception("результат %s", res.get("id"))
        if now - self._cleaned > CLEANUP_EVERY:
            self._cleaned = now
            self.store.cleanup(now)

    async def _send_card(self, bot, b, sessions: list, online: bool, now: float) -> None:
        rows = core.card_buttons(b, sessions)
        text = core.card_text(b, sessions, online)
        if b.card_msg_id:
            try:
                await bot.delete_message(chat_id=b.chat_id, message_id=b.card_msg_id)
            except TelegramError:
                pass
        sent = await bot.send_message(chat_id=b.chat_id, text=text, reply_markup=_markup(rows))
        core.mark_card(self.store, b, sent.message_id, now)

    async def _apply(self, bot, res: dict, sessions: list) -> None:
        """Итог с Мака → карточка: ✅ доставлено (папка на Маке) или ❌ причина и снова кнопки сессий."""
        b = core.apply_result(self.store, res)
        if b is None or not b.card_msg_id:
            return
        rows = None
        if res.get("ok"):
            text = f"{core.head_line(b)}\n\n✅ {res.get('text', 'Доставлено')}"
            if res.get("path"):
                text += f"\nФайлы: {res['path']}"
        else:
            text = f"{core.head_line(b)}\n\n❌ Не доставлено: {res.get('text', 'ошибка')}\nВыбери другую сессию:"
            rows = core.card_buttons(b, sessions)
            self.store.save(b)
        try:
            await bot.edit_message_text(text, chat_id=b.chat_id, message_id=b.card_msg_id,
                                        reply_markup=_markup(rows))
        except TelegramError as e:
            log.warning("карточка %s: %r", b.id, e)

    async def loop(self, bot, every: float = 1.0) -> None:
        while True:
            try:
                await self.tick(bot)
            except Exception:
                log.exception("inbox tick")
            await asyncio.sleep(every)

    # ---------- кнопки ----------
    def _queued_text(self, b, now: float) -> str:
        where = (f"новая сессия «{b.target['name']}» (вкладка iTerm)" if b.target["type"] == "new"
                 else f"«{b.target['name']}»")
        text = f"{core.head_line(b)}\n\n📤 В очереди → {where}."
        if not self.mac_online(now):
            text += "\n💤 Мак не на связи — доставлю, когда проснётся."
        return text

    async def on_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        if not self.is_admin(q.from_user.id):
            await q.answer("⛔ Только для админа")
            return
        parts = q.data.split(":")
        action, bid = parts[1], parts[2] if len(parts) > 2 else ""
        now = self.clock()
        try:
            if action == "to":
                b = core.choose(self.store, bid, idx=int(parts[3]))
                text, rows = self._queued_text(b, now), None
            elif action == "auto":
                b = core.choose(self.store, bid, name=None)
                text, rows = self._queued_text(b, now), None
            elif action == "new":
                b = core.start_naming(self.store, bid)
                text = (f"{core.head_line(b)}\n\nКак назвать новую сессию? Напиши имя одним сообщением "
                        f"или нажми «Без имени».")
                rows = core.naming_buttons(b)
            elif action == "cancel":
                b = core.cancel(self.store, bid)
                text, rows = f"{core.head_line(b)}\n\n✖️ Отменено.", None
            else:
                await q.answer()
                return
        except (ValueError, TypeError, IndexError, AttributeError):
            await q.answer("Эта пачка уже отправлена или кнопка устарела")
            return
        await q.answer()
        try:
            await q.edit_message_text(text, reply_markup=_markup(rows))
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
