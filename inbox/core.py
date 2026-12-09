"""Пачка пересланных сообщений: сбор, карточка с кнопками сессий, выбор — без типов Telegram (тестируется фейками).

Пересланное — сообщения пачки. Своё: текст и голос — указание Никиты, фото/файлы — тоже содержимое пачки.
Пачка открыта, пока не выбрана сессия; после выбора новое сообщение начинает новую пачку.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Optional

from inbox.store import Store

QUIET = 2.5                  # с тишины после последнего сообщения — пачка собрана, показать карточку
CARD_LIMIT = 3800            # Telegram: до 4096 символов в сообщении
LINE_CHARS = 140
PERM = 5 * 3600              # время в карточке — пермское
HIDE = ("Входящие",)         # служебные сессии — не адресаты
MEDIA_NAMES = {"photo": "фото", "voice": "голосовое", "audio": "аудио", "video_note": "кружок",
               "video": "видео", "document": "файл", "sticker": "стикер", "other": "вложение"}


@dataclass
class Item:
    kind: str = "text"            # text|photo|voice|audio|video_note|video|document|sticker|other
    text: str = ""                # текст или подпись
    from_name: str = ""           # автор оригинала (для пересланных) или «Никита»
    date: float = 0.0             # время оригинала
    file: str = ""                # путь внутри пачки: files/…
    file_name: str = ""
    duration: int = 0             # с — голос/аудио/видео
    note: str = ""                # например «больше 20 МБ — бот не может скачать»
    forwarded: bool = False

    @classmethod
    def from_dict(cls, d: dict) -> "Item":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


@dataclass
class Bundle:
    id: str
    chat_id: int
    created: float
    updated: float
    items: list = field(default_factory=list)
    instruction: list = field(default_factory=list)
    status: str = "collecting"    # collecting|ready|naming|queued|delivered|failed|cancelled
    target: Optional[dict] = None   # {"type": "session"|"new", "name": …}
    card_msg_id: Optional[int] = None
    card_shown: float = 0.0       # значение updated, по которому показана карточка
    offered: list = field(default_factory=list)   # имена сессий на кнопках (по индексу кнопки)
    result: Optional[dict] = None

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Bundle":
        b = cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})
        b.items = [Item.from_dict(x) for x in d.get("items") or []]
        b.instruction = [Item.from_dict(x) for x in d.get("instruction") or []]
        return b


def is_instruction(item: Item) -> bool:
    return not item.forwarded and item.kind in ("text", "voice", "audio")


def add_message(store: Store, chat_id: int, item: Item, now: Optional[float] = None) -> Bundle:
    now = now or time.time()
    b = store.open_bundle(chat_id) or store.new_bundle(chat_id, now)
    (b.instruction if is_instruction(item) else b.items).append(item)
    b.updated = now
    store.save(b)
    return b


def due_cards(store: Store, now: Optional[float] = None, quiet: float = QUIET) -> list:
    """Пачки, у которых карточку пора показать или обновить: были изменения и после них quiet секунд тишины."""
    now = now or time.time()
    return [b for b in store.all()
            if b.status in ("collecting", "ready") and b.updated > b.card_shown and now - b.updated >= quiet]


def mark_card(store: Store, b: Bundle, msg_id: int, now: Optional[float] = None) -> Bundle:
    b.card_msg_id, b.card_shown, b.status = msg_id, b.updated, "ready"
    store.save(b)
    return b


def start_naming(store: Store, bid: str) -> Bundle:
    b = store.load(bid)
    if b is None or b.status not in ("collecting", "ready", "failed"):
        raise ValueError("пачка уже отправлена или отменена")
    b.status = "naming"
    store.save(b)
    return b


def auto_name(b: Bundle, now: Optional[float] = None) -> str:
    words = " ".join(i.text for i in b.instruction if i.kind == "text").split()[:3]
    if not words:
        authors = [i.from_name for i in b.items if i.from_name]
        words = authors[:1] or ["пересылка"]
    return "TG " + " ".join(words)[:40] + " " + _hm(now or time.time())


def choose(store: Store, bid: str, idx: Optional[int] = None, name: Optional[str] = None) -> Bundle:
    """Кнопка сессии (idx — индекс в offered) или новая сессия (name)."""
    b = store.load(bid)
    if b is None or b.status not in ("collecting", "ready", "naming", "failed"):
        raise ValueError("пачка уже отправлена или отменена")
    if idx is not None:
        if not 0 <= idx < len(b.offered):
            raise ValueError("кнопка устарела")
        b.target = {"type": "session", "name": b.offered[idx]}
    else:
        b.target = {"type": "new", "name": (name or "").strip() or auto_name(b)}
    store.enqueue(b)
    return b


def cancel(store: Store, bid: str) -> Bundle:
    b = store.load(bid)
    b.status = "cancelled"
    store.save(b)
    store.unqueue(bid)
    return b


def apply_result(store: Store, res: dict) -> Optional[Bundle]:
    b = store.load(res["id"])
    store.drop_result(res["id"])
    store.unqueue(res["id"])
    if b is None:
        return None
    b.status = "delivered" if res.get("ok") else "failed"
    b.result = res
    b.updated = float(res.get("at") or time.time())
    store.save(b)
    return b


# ---------- карточка ----------
def _hm(ts: float) -> str:
    return time.strftime("%H:%M", time.gmtime(ts + PERM))


def _dur(sec: int) -> str:
    return f"{sec // 60}:{sec % 60:02d}"


def _plural(n: int, one: str, few: str, many: str) -> str:
    n100, n10 = n % 100, n % 10
    w = one if n10 == 1 and n100 != 11 else few if 2 <= n10 <= 4 and not 12 <= n100 <= 14 else many
    return f"{n} {w}"


def _line(i: Item) -> str:
    what = i.text.replace("\n", " ").strip()
    if i.kind != "text":
        tag = MEDIA_NAMES.get(i.kind, "вложение")
        if i.kind == "document" and i.file_name:
            tag += f" {i.file_name}"
        if i.duration:
            tag += f" {_dur(i.duration)}"
        if i.note:
            tag += f" ({i.note})"
        what = f"[{tag}]" + (f" {what}" if what else "")
    if len(what) > LINE_CHARS:
        what = what[:LINE_CHARS - 1] + "…"
    who = i.from_name or "?"
    return f"• {who} {_hm(i.date) if i.date else ''}: {what}".replace("  :", ":")


def head_line(b: Bundle) -> str:
    """Первая строка карточки: сколько сообщений, от кого, какие вложения."""
    n = len(b.items)
    authors = sorted({i.from_name for i in b.items if i.from_name})
    counts = {}
    for i in b.items:
        if i.kind != "text":
            counts[i.kind] = counts.get(i.kind, 0) + 1
    media = ", ".join(f"{c} {MEDIA_NAMES.get(k, k)}" for k, c in counts.items())
    head = "📥 " + (_plural(n, "сообщение", "сообщения", "сообщений") if n else "Без пересланных сообщений")
    if authors:
        head += " от " + ", ".join(authors[:5]) + (f" и ещё {len(authors) - 5}" if len(authors) > 5 else "")
    if media:
        head += f" — {media}"
    if not n and b.instruction:
        head = "📥 Задание без пересланных сообщений"
    return head


def card_text(b: Bundle, sessions: list, mac_online: bool) -> str:
    head = head_line(b)
    instr = []
    for i in b.instruction:
        if i.kind == "text":
            instr.append(f"«{i.text.strip()}»")
        else:
            instr.append(f"🎤 указание голосом {_dur(i.duration)} (расшифрую на Маке)")
    tail = ("✍️ Указание: " + " ".join(instr)) if instr else \
        "✍️ Указания нет — допиши текстом или голосом, что сделать (или сразу выбери сессию)."
    tail += "\n\nКуда отправить?"
    if not mac_online:
        tail += "\n💤 Мак сейчас не на связи — доставлю, когда проснётся."
    lines = [_line(i) for i in b.items]
    room = CARD_LIMIT - len(head) - len(tail) - 40
    body, used = [], 0
    for k, ln in enumerate(lines):
        if used + len(ln) + 1 > room:
            body.append(f"… ещё {len(lines) - k}")
            break
        body.append(ln)
        used += len(ln) + 1
    text = head + ("\n\n" + "\n".join(body) if body else "") + "\n\n" + tail
    if len(text) > CARD_LIMIT:                      # очень длинное указание
        text = text[:CARD_LIMIT - 1] + "…"
    return text


def card_buttons(b: Bundle, sessions: list) -> list:
    """Кнопки: живые сессии (именованные по алфавиту, безымянные desktop-* в конце, ⏳ — занята), новая, отмена.
    Порядок имён сохраняется в пачке: callback несёт только индекс (лимит Telegram — 64 байта)."""
    named = [s for s in sessions if s.get("name") and s["name"] not in HIDE]
    named.sort(key=lambda s: (s["name"].startswith("desktop-"), s["name"].casefold()))
    b.offered = [s["name"] for s in named]
    btns = [((("⏳ " if s.get("status") == "busy" else "") + s["name"])[:40], f"inbox:to:{b.id}:{k}")
            for k, s in enumerate(named)]
    rows = [btns[k:k + 2] for k in range(0, len(btns), 2)]
    rows.append([("🆕 Новая сессия", f"inbox:new:{b.id}"), ("✖️ Отмена", f"inbox:cancel:{b.id}")])
    return rows


def naming_buttons(b: Bundle) -> list:
    return [[("Без имени", f"inbox:auto:{b.id}"), ("✖️ Отмена", f"inbox:cancel:{b.id}")]]
