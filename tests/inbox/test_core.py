"""Пачка пересланных сообщений: сбор, указание, карточка, выбор сессии, очередь для Мака."""
import json
import os

import pytest

from inbox.core import (CARD_LIMIT, QUIET, Item, add_message, apply_result, auto_name, card_buttons, card_text,
                        choose, due_cards, mark_card, start_naming)
from inbox.store import Store

CHAT = 208210577
T0 = 1_800_000_000.0


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path))


def fwd(text, who="Иван Петров", kind="text", **kw):
    return Item(kind=kind, text=text, from_name=who, date=T0 - 3600, forwarded=True, **kw)


def own(text="", kind="text", **kw):
    return Item(kind=kind, text=text, from_name="Никита", date=T0, forwarded=False, **kw)


SESSIONS = [{"name": "Кортрос", "kind": "interactive", "status": "idle"},
            {"name": "desktop-3b", "kind": "interactive", "status": "idle"},
            {"name": "REHAU", "kind": "interactive", "status": "busy"},
            {"name": "Горбилет", "kind": "interactive", "status": "idle"},
            {"name": "Входящие", "kind": "interactive", "status": "idle"},
            {"name": "ТБанк CVM", "kind": "background", "status": "idle"}]


def test_forwards_are_messages_and_own_text_is_the_instruction(store):
    for i, t in enumerate(["привет", "вот макет", "жду ответа"]):
        add_message(store, CHAT, fwd(t), T0 + i)
    b = add_message(store, CHAT, own("ответь им вежливо, срок пятница"), T0 + 3)
    assert [i.text for i in b.items] == ["привет", "вот макет", "жду ответа"]
    assert [i.text for i in b.instruction] == ["ответь им вежливо, срок пятница"]
    assert b.status == "collecting"


def test_own_voice_is_instruction_own_photo_is_content(store):
    add_message(store, CHAT, fwd("скрин ниже"), T0)
    add_message(store, CHAT, own(kind="photo", file="files/1.jpg"), T0 + 1)
    b = add_message(store, CHAT, own(kind="voice", file="files/2.ogg", duration=12), T0 + 2)
    assert [i.kind for i in b.items] == ["text", "photo"]
    assert [(i.kind, i.duration) for i in b.instruction] == [("voice", 12)]


def test_message_after_queueing_starts_a_new_bundle(store):
    b = add_message(store, CHAT, fwd("первая пачка"), T0)
    card_buttons(b, SESSIONS)
    mark_card(store, b, 11, T0 + 3)
    b = choose(store, b.id, idx=0)
    assert b.status == "queued" and os.path.exists(os.path.join(store.root, "queue", b.id))
    b2 = add_message(store, CHAT, fwd("вторая"), T0 + 10)
    assert b2.id != b.id and [i.text for i in b2.items] == ["вторая"]


def test_card_is_due_only_after_quiet_and_again_after_changes(store):
    b = add_message(store, CHAT, fwd("раз"), T0)
    assert due_cards(store, T0 + QUIET - 0.1) == []
    (d,) = due_cards(store, T0 + QUIET)
    mark_card(store, d, 42, T0 + QUIET)
    assert due_cards(store, T0 + 10) == []
    b = add_message(store, CHAT, own("сделай так"), T0 + 11)            # дописал указание — карточку обновить
    assert b.status == "ready"
    assert [x.id for x in due_cards(store, T0 + 11 + QUIET)] == [b.id]


def test_state_survives_restart(store, tmp_path):
    b = add_message(store, CHAT, fwd("до перезапуска"), T0)
    s2 = Store(str(tmp_path))
    assert s2.open_bundle(CHAT).id == b.id
    assert [i.text for i in s2.load(b.id).items] == ["до перезапуска"]


def test_card_text_lists_authors_media_and_instruction(store):
    add_message(store, CHAT, fwd("в пятницу созвон", who="Анна (Кортрос)"), T0)
    add_message(store, CHAT, fwd("", kind="photo", file="files/a.jpg"), T0 + 1)
    add_message(store, CHAT, fwd("", kind="voice", file="files/v.ogg", duration=42), T0 + 2)
    add_message(store, CHAT, fwd("", kind="document", file="files/tz.pdf", file_name="ТЗ.pdf"), T0 + 3)
    b = add_message(store, CHAT, own(kind="voice", file="files/i.ogg", duration=9), T0 + 4)
    t = card_text(b, SESSIONS, mac_online=True)
    assert "4 сообщения" in t and "Анна (Кортрос), Иван Петров" in t
    assert "1 фото" in t and "1 голосовое" in t and "ТЗ.pdf" in t
    assert "указание голосом 0:09" in t and "Куда отправить" in t
    assert "не на связи" not in t


def test_card_without_instruction_and_with_mac_offline(store):
    b = add_message(store, CHAT, fwd("текст"), T0)
    t = card_text(b, SESSIONS, mac_online=False)
    assert "Указания нет" in t and "Мак сейчас не на связи" in t


def test_long_bundle_card_is_trimmed(store):
    for i in range(40):
        add_message(store, CHAT, fwd(f"сообщение номер {i} " + "x" * 200), T0 + i)
    b = store.open_bundle(CHAT)
    t = card_text(b, SESSIONS, mac_online=True)
    assert len(t) <= CARD_LIMIT and "ещё" in t


def test_buttons_named_sessions_first_busy_marked_short_callbacks(store):
    b = add_message(store, CHAT, fwd("x"), T0)
    rows = card_buttons(b, SESSIONS)
    mark_card(store, b, 7, T0 + 3)                          # карточка ушла — порядок кнопок сохранён
    flat = [btn for row in rows for btn in row]
    labels = [lbl for lbl, _ in flat]
    assert labels[:5] == ["⏳ REHAU", "Горбилет", "Кортрос", "ТБанк CVM", "desktop-3b"]   # по алфавиту, безымянные — в конце
    assert "Входящие" not in labels
    assert labels[-2:] == ["🆕 Новая сессия", "✖️ Отмена"]
    assert all(len(data.encode()) <= 64 for _, data in flat)
    assert store.load(b.id).offered[-1] == "desktop-3b"       # индексы кнопок → имена сохранены


def test_choose_session_by_index_and_new_session_by_name(store):
    b = add_message(store, CHAT, fwd("x"), T0)
    card_buttons(b, SESSIONS)
    mark_card(store, b, 7, T0 + 3)
    b = store.load(b.id)
    i = b.offered.index("Кортрос")
    assert choose(store, b.id, idx=i).target == {"type": "session", "name": "Кортрос"}
    b2 = add_message(store, CHAT, own("проанализируй переписку с Дашей"), T0 + 5)
    start_naming(store, b2.id)
    assert store.open_bundle(CHAT).status == "naming"
    assert choose(store, b2.id, name="Даша переписка").target == {"type": "new", "name": "Даша переписка"}


def test_auto_name_from_instruction(store):
    b = add_message(store, CHAT, own("проанализируй переписку с Дашей про отпуск"), T0)
    assert auto_name(b, T0).startswith("TG проанализируй переписку с")


def test_result_marks_bundle_and_cleanup_removes_old(store):
    b = add_message(store, CHAT, fwd("x"), T0)
    card_buttons(b, SESSIONS)
    mark_card(store, b, 7, T0 + 3)
    b = choose(store, b.id, idx=0)
    assert not os.path.exists(os.path.join(store.root, "results", b.id + ".json"))
    os.makedirs(os.path.join(store.root, "results"), exist_ok=True)
    with open(os.path.join(store.root, "results", b.id + ".json"), "w") as f:
        json.dump({"id": b.id, "ok": True, "text": "доставлено в «Горбилет»", "at": T0 + 20}, f)
    (res,) = store.results()
    b = apply_result(store, res)
    assert b.status == "delivered" and b.result["ok"] and store.results() == []
    assert not os.path.exists(os.path.join(store.root, "queue", b.id))
    store.cleanup(T0 + 20 + 86400 + 1)
    assert not os.path.exists(os.path.join(store.root, "bundles", b.id))


def test_mac_seen_and_sessions_from_mac_files(store):
    assert store.sessions() == [] and store.mac_seen() == 0
    with open(os.path.join(store.root, "sessions.json"), "w") as f:
        json.dump({"updated": T0, "sessions": SESSIONS}, f)
    with open(os.path.join(store.root, "mac.json"), "w") as f:
        json.dump({"seen": T0}, f)
    assert store.sessions()[0]["name"] == "Кортрос" and store.mac_seen() == T0


def test_stale_button_index_is_rejected(store):
    b = add_message(store, CHAT, fwd("x"), T0)
    card_buttons(b, SESSIONS[:1])
    mark_card(store, b, 7, T0 + 3)
    with pytest.raises(ValueError):
        choose(store, b.id, idx=5)
    assert store.load(b.id).status == "ready"


# ---------- после ревью 09.12 ----------
def test_mark_card_keeps_message_added_while_card_was_sending(store):
    b = add_message(store, CHAT, fwd("раз"), T0)
    card_buttons(b, SESSIONS)                                         # отрисовали по снимку b
    add_message(store, CHAT, own("и сроки до пятницы"), T0 + 2.6)      # пока карточка отправлялась
    mark_card(store, b, 7, T0 + 2.7)
    fresh = store.load(b.id)
    assert [i.text for i in fresh.instruction] == ["и сроки до пятницы"] and fresh.card_msg_id == 7
    assert [x.id for x in due_cards(store, T0 + 2.6 + QUIET)] == [b.id]   # карточку обновить


def test_new_session_name_is_sanitized_and_short(store):
    b = add_message(store, CHAT, fwd("x"), T0)
    b = choose(store, b.id, name="Ответ\x15rm -rf ~\n" + "я" * 300)
    name = b.target["name"]
    assert len(name) <= 60 and "\x15" not in name and "\n" not in name and name.startswith("Ответ")


def test_cancel_only_open_or_queued(store):
    from inbox.core import cancel
    with pytest.raises(ValueError):
        cancel(store, "нет-такой")
    b = add_message(store, CHAT, fwd("x"), T0)
    card_buttons(b, SESSIONS)
    mark_card(store, b, 7, T0 + 3)
    b = choose(store, b.id, idx=0)
    assert cancel(store, b.id).status == "cancelled"
    with pytest.raises(ValueError):
        cancel(store, b.id)


def test_forgotten_open_bundle_is_not_extended_after_30_min(store):
    b1 = add_message(store, CHAT, fwd("утром"), T0)
    b2 = add_message(store, CHAT, fwd("вечером"), T0 + 31 * 60)
    assert b1.id != b2.id and [i.text for i in store.load(b1.id).items] == ["утром"]


def test_caption_on_own_photo_is_also_the_instruction(store):
    b = add_message(store, CHAT, own("сделай из этого скрина таблицу", kind="photo", file="files/1.jpg"), T0)
    assert [i.kind for i in b.items] == ["photo"] and [i.text for i in b.instruction] == [
        "сделай из этого скрина таблицу"]
