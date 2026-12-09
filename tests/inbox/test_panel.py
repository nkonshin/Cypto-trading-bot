"""Бот: приём пересланных сообщений админа, карточка с кнопками сессий, выбор, результаты с Мака."""
import asyncio
import datetime as dt
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from inbox.store import Store

ADMIN, OTHER = 208210577, 111
T0 = 1_800_000_000.0
SESSIONS = [{"name": "Кортрос", "kind": "interactive", "status": "idle"},
            {"name": "REHAU", "kind": "interactive", "status": "busy"}]


@pytest.fixture
def store(tmp_path):
    s = Store(str(tmp_path))
    with open(os.path.join(s.root, "sessions.json"), "w") as f:
        json.dump({"updated": T0, "sessions": SESSIONS}, f)
    with open(os.path.join(s.root, "mac.json"), "w") as f:
        json.dump({"seen": T0}, f)
    return s


def panel(store):
    """Часы идут: каждый вызов — на 0.01 с позже (как в жизни, сообщения не бывают одновременными)."""
    from telegram_ui.inbox_panel import InboxPanel
    ticks = iter(range(10 ** 6))
    return InboxPanel(lambda uid: uid == ADMIN, store, clock=lambda: T0 + 5 + next(ticks) * 0.01)


class FakeFile:
    def __init__(self, data=b"bytes"):
        self.data = data

    async def download_to_drive(self, path):
        with open(path, "wb") as f:
            f.write(self.data)


class FakeBot:
    def __init__(self):
        self.sent, self.deleted, self.edited, self.n = [], [], [], 100
        self.get_file = AsyncMock(return_value=FakeFile())

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.n += 1
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, markup=reply_markup, message_id=self.n))
        return SimpleNamespace(message_id=self.n)

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)

    async def edit_message_text(self, text, chat_id=None, message_id=None, reply_markup=None, **kw):
        self.edited.append(SimpleNamespace(text=text, message_id=message_id, markup=reply_markup))


def msg(uid=ADMIN, text=None, caption=None, origin=None, photo=None, voice=None, document=None, video_note=None,
        audio=None, video=None, sticker=None):
    m = SimpleNamespace(text=text, caption=caption, forward_origin=origin, photo=photo or [], voice=voice,
                        document=document, video_note=video_note, audio=audio, video=video, sticker=sticker,
                        date=dt.datetime.fromtimestamp(T0, dt.timezone.utc), reply_text=AsyncMock())
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=uid), effective_chat=SimpleNamespace(id=uid), message=m)
    return upd


def ctx(bot, user_data=None):
    return SimpleNamespace(bot=bot, user_data=user_data if user_data is not None else {})


def user_origin(name="Иван Петров"):
    return SimpleNamespace(sender_user=SimpleNamespace(full_name=name), date=dt.datetime.fromtimestamp(T0 - 600,
                                                                                                    dt.timezone.utc))


def run(c):
    return asyncio.run(c)


def test_forwarded_text_and_photo_go_into_one_bundle_with_files(store):
    p, bot = panel(store), FakeBot()
    run(p.on_message(msg(text="созвон в пятницу", origin=user_origin()), ctx(bot)))
    photo = [SimpleNamespace(file_id="small", file_size=10), SimpleNamespace(file_id="big", file_size=900)]
    run(p.on_message(msg(caption="макет", photo=photo, origin=user_origin("Анна")), ctx(bot)))
    b = store.open_bundle(ADMIN)
    assert [(i.kind, i.from_name, i.text) for i in b.items] == [("text", "Иван Петров", "созвон в пятницу"),
                                                                 ("photo", "Анна", "макет")]
    assert bot.get_file.call_args[0][0] == "big"                       # самое большое фото
    assert os.path.exists(os.path.join(store.bundle_dir(b.id), b.items[1].file))
    assert b.items[0].date == T0 - 600


def test_own_text_is_instruction_and_others_and_admin_flow_are_ignored(store):
    p, bot = panel(store), FakeBot()
    run(p.on_message(msg(uid=OTHER, text="чужой", origin=user_origin()), ctx(bot)))
    run(p.on_message(msg(text="12345"), ctx(bot, {"admin_action": "add_user"})))
    assert store.open_bundle(ADMIN) is None and store.open_bundle(OTHER) is None
    run(p.on_message(msg(text="сделай выжимку"), ctx(bot)))
    assert [i.text for i in store.open_bundle(ADMIN).instruction] == ["сделай выжимку"]


def test_voice_document_and_too_big_file(store):
    p, bot = panel(store), FakeBot()
    run(p.on_message(msg(voice=SimpleNamespace(file_id="v", file_size=5000, duration=42), origin=user_origin()),
                     ctx(bot)))
    doc = SimpleNamespace(file_id="d", file_size=30 * 1024 * 1024, file_name="ТЗ финал.pdf")
    run(p.on_message(msg(document=doc, origin=user_origin()), ctx(bot)))
    run(p.on_message(msg(voice=SimpleNamespace(file_id="mine", file_size=900, duration=9)), ctx(bot)))
    b = store.open_bundle(ADMIN)
    v, d = b.items
    assert (v.kind, v.duration) == ("voice", 42) and v.file.endswith(".ogg")
    assert (d.kind, d.file, d.file_name) == ("document", "", "ТЗ финал.pdf") and "20 МБ" in d.note
    assert [(i.kind, i.duration) for i in b.instruction] == [("voice", 9)]
    assert bot.get_file.call_count == 2                                  # большой файл не качали


def test_card_after_quiet_then_resent_at_bottom_when_bundle_changes(store):
    p, bot = panel(store), FakeBot()
    run(p.on_message(msg(text="раз", origin=user_origin()), ctx(bot)))
    run(p.tick(bot, now=T0 + 0.5))
    assert bot.sent == []
    run(p.tick(bot, now=store.open_bundle(ADMIN).updated + 3))
    (card,) = bot.sent
    assert "1 сообщение от Иван Петров" in card.text
    labels = [b.text for row in card.markup.inline_keyboard for b in row]
    assert labels == ["⏳ REHAU", "Кортрос", "🆕 Новая сессия", "✖️ Отмена"]
    run(p.on_message(msg(text="ответь им"), ctx(bot)))
    run(p.tick(bot, now=store.open_bundle(ADMIN).updated + 3))
    assert bot.deleted == [card.message_id] and "«ответь им»" in bot.sent[-1].text


def _card(p, store, bot):
    run(p.on_message(msg(text="раз", origin=user_origin()), ctx(bot)))
    run(p.tick(bot, now=store.open_bundle(ADMIN).updated + 3))
    return store.open_bundle(ADMIN), bot.sent[-1]


def button(card, label):
    return next(btn.callback_data for row in card.markup.inline_keyboard for btn in row if btn.text == label)


def cb(data, uid=ADMIN):
    q = SimpleNamespace(data=data, from_user=SimpleNamespace(id=uid), answer=AsyncMock(),
                        edit_message_text=AsyncMock(), message=SimpleNamespace(chat_id=uid))
    return SimpleNamespace(callback_query=q)


def test_choose_session_button_queues_for_mac(store):
    p, bot = panel(store), FakeBot()
    b, card = _card(p, store, bot)
    data = button(card, "Кортрос")
    u = cb(data)
    run(p.on_callback(u, ctx(bot)))
    assert store.load(b.id).target == {"type": "session", "name": "Кортрос"}
    assert os.path.exists(os.path.join(store.root, "queue", b.id))
    assert "В очереди → «Кортрос»" in u.callback_query.edit_message_text.call_args[0][0]
    u2 = cb(data, uid=OTHER)
    run(p.on_callback(u2, ctx(bot)))
    u2.callback_query.answer.assert_called_once()
    u3 = cb(data)                                                        # повторное нажатие
    run(p.on_callback(u3, ctx(bot)))
    assert "уже" in u3.callback_query.answer.call_args[0][0]


def test_new_session_asks_name_then_takes_next_text(store):
    p, bot = panel(store), FakeBot()
    b, card = _card(p, store, bot)
    u = cb(f"inbox:new:{b.id}")
    run(p.on_callback(u, ctx(bot)))
    assert "Как назвать" in u.callback_query.edit_message_text.call_args[0][0]
    m = msg(text="Кортрос — ответ Анне")
    run(p.on_message(m, ctx(bot)))
    b = store.load(b.id)
    assert b.target == {"type": "new", "name": "Кортрос — ответ Анне"} and b.status == "queued"
    assert b.instruction == []                                           # имя — не указание
    assert "новая сессия «Кортрос — ответ Анне»" in m.message.reply_text.call_args[0][0]


def test_new_session_without_name_and_cancel(store):
    p, bot = panel(store), FakeBot()
    b, _ = _card(p, store, bot)
    run(p.on_callback(cb(f"inbox:new:{b.id}"), ctx(bot)))
    u = cb(f"inbox:auto:{b.id}")
    run(p.on_callback(u, ctx(bot)))
    assert store.load(b.id).target["name"].startswith("TG ")
    b2, _ = _card(p, store, bot)
    u = cb(f"inbox:cancel:{b2.id}")
    run(p.on_callback(u, ctx(bot)))
    assert store.load(b2.id).status == "cancelled" and "Отменено" in u.callback_query.edit_message_text.call_args[0][0]


def test_results_from_mac_update_the_card(store):
    p, bot = panel(store), FakeBot()
    b, card = _card(p, store, bot)
    run(p.on_callback(cb(button(card, "Кортрос")), ctx(bot)))
    with open(os.path.join(store.root, "results", b.id + ".json"), "w") as f:
        json.dump({"id": b.id, "ok": True, "text": "Доставлено в «Кортрос»", "path": "~/Inbox/x", "at": T0 + 9}, f)
    run(p.tick(bot, now=T0 + 10))
    e = bot.edited[-1]
    assert e.message_id == card.message_id and "✅ Доставлено в «Кортрос»" in e.text and "~/Inbox/x" in e.text
    b2, card2 = _card(p, store, bot)
    run(p.on_callback(cb(button(card2, "Кортрос")), ctx(bot)))
    with open(os.path.join(store.root, "results", b2.id + ".json"), "w") as f:
        json.dump({"id": b2.id, "ok": False, "text": "сессии «Кортрос» нет среди живых", "at": T0 + 30}, f)
    run(p.tick(bot, now=T0 + 31))
    e = bot.edited[-1]
    assert "❌" in e.text and "нет среди живых" in e.text
    assert any("inbox:to:" in btn.callback_data for row in e.markup.inline_keyboard for btn in row)
    assert store.load(b2.id).status == "failed"


def test_queue_card_says_when_mac_is_asleep(store):
    with open(os.path.join(store.root, "mac.json"), "w") as f:
        json.dump({"seen": T0 - 3600}, f)
    p, bot = panel(store), FakeBot()
    b, card = _card(p, store, bot)
    assert "не на связи" in card.text
    u = cb(button(card, "Кортрос"))
    run(p.on_callback(u, ctx(bot)))
    assert "доставлю, когда проснётся" in u.callback_query.edit_message_text.call_args[0][0]


# ---------- после ревью 09.12 ----------
def test_instruction_sent_while_card_is_being_sent_is_not_lost(store):
    p, bot = panel(store), FakeBot()
    run(p.on_message(msg(text="раз", origin=user_origin()), ctx(bot)))
    real = bot.send_message

    async def slow_send(chat_id, text, reply_markup=None, **kw):
        await p.on_message(msg(text="и сроки до пятницы"), ctx(bot))      # Никита дописал в этот момент
        return await real(chat_id, text, reply_markup=reply_markup)
    bot.send_message = slow_send
    run(p.tick(bot, now=store.open_bundle(ADMIN).updated + 3))
    b = store.open_bundle(ADMIN)
    assert [i.text for i in b.instruction] == ["и сроки до пятницы"]
    bot.send_message = real
    run(p.tick(bot, now=b.updated + 3))
    assert "«и сроки до пятницы»" in bot.sent[-1].text


def test_one_broken_card_does_not_block_results(store):
    p, bot = panel(store), FakeBot()
    b1, card = _card(p, store, bot)
    run(p.on_callback(cb(button(card, "Кортрос")), ctx(bot)))
    run(p.on_message(msg(text="вторая", origin=user_origin()), ctx(bot)))
    with open(os.path.join(store.root, "results", b1.id + ".json"), "w") as f:
        json.dump({"id": b1.id, "ok": True, "text": "Доставлено в «Кортрос»", "at": T0 + 9}, f)

    async def broken(*a, **kw):
        raise RuntimeError("telegram down")
    bot.send_message = broken
    run(p.tick(bot, now=store.open_bundle(ADMIN).updated + 3))
    assert store.load(b1.id).status == "delivered"


def test_forwarded_contact_or_location_is_kept_as_unsupported_item(store):
    p, bot = panel(store), FakeBot()
    m = msg(origin=user_origin())
    m.message.location = SimpleNamespace(latitude=58.0, longitude=56.2)
    run(p.on_message(m, ctx(bot)))
    (it,) = store.open_bundle(ADMIN).items
    assert it.kind == "other" and "геолокация" in it.note


def test_own_unsupported_message_does_not_create_empty_bundle(store):
    p, bot = panel(store), FakeBot()
    m = msg()
    m.message.location = SimpleNamespace(latitude=58.0, longitude=56.2)
    run(p.on_message(m, ctx(bot)))
    assert store.open_bundle(ADMIN) is None


def test_very_long_name_reply_stays_within_telegram_limit(store):
    p, bot = panel(store), FakeBot()
    b, _ = _card(p, store, bot)
    run(p.on_callback(cb(f"inbox:new:{b.id}"), ctx(bot)))
    m = msg(text="Имя " + "длинное " * 700)
    run(p.on_message(m, ctx(bot)))
    assert len(m.message.reply_text.call_args[0][0]) <= 4096 and len(store.load(b.id).target["name"]) <= 60


def test_handler_filters_skip_commands_and_group_chats(store):
    from telegram import Chat, Message, MessageEntity, Update, User
    (h, group), _ = panel(store).handlers()
    assert group == -1
    me = User(id=ADMIN, first_name="N", is_bot=False)
    when = dt.datetime.fromtimestamp(T0, dt.timezone.utc)

    def upd(text, chat_type="private", entities=None):
        m = Message(1, when, Chat(ADMIN, chat_type), from_user=me, text=text, entities=entities)
        return Update(1, message=m)
    assert h.check_update(upd("привет"))
    assert not h.check_update(upd("/copy", entities=[MessageEntity("bot_command", 0, 5)]))
    assert not h.check_update(upd("привет", chat_type="group"))
