"""Хранилище входящих на сервере (том bot-data бота: /app/data/inbox).

bundles/<id>/bundle.json + files/   — пачки (пишет бот)
queue/<id>                          — пачка ждёт Мак (пишет бот, убирает бот по результату)
results/<id>.json                   — итог доставки (пишет агент на Маке, забирает бот)
sessions.json, mac.json             — живые сессии и отметка «Мак на связи» (пишет агент на Маке)
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from typing import Optional

OPEN = ("collecting", "ready", "naming")
DONE_KEEP = 86400            # доставленные / отменённые — сутки на сервере (копия уже на Маке)
STALE_KEEP = 3 * 86400       # недоставленные — трое суток


def _read(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


class Store:
    def __init__(self, root: str):
        self.root = root
        for d in ("bundles", "queue", "results"):
            os.makedirs(os.path.join(root, d), exist_ok=True)

    # ---------- пачки ----------
    def bundle_dir(self, bid: str) -> str:
        return os.path.join(self.root, "bundles", bid)

    def files_dir(self, bid: str) -> str:
        d = os.path.join(self.bundle_dir(bid), "files")
        os.makedirs(d, exist_ok=True)
        return d

    def new_bundle(self, chat_id: int, now: Optional[float] = None):
        from inbox.core import Bundle
        now = now or time.time()
        bid = time.strftime("%m%d-%H%M%S", time.gmtime(now)) + "-" + uuid.uuid4().hex[:4]
        b = Bundle(id=bid, chat_id=chat_id, created=now, updated=now)
        self.save(b)
        return b

    def save(self, b) -> None:
        _write(os.path.join(self.bundle_dir(b.id), "bundle.json"), b.to_dict())

    def load(self, bid: str):
        from inbox.core import Bundle
        d = _read(os.path.join(self.bundle_dir(bid), "bundle.json"), None)
        return Bundle.from_dict(d) if d else None

    def all(self) -> list:
        out = []
        for bid in sorted(os.listdir(os.path.join(self.root, "bundles"))):
            b = self.load(bid)
            if b is not None:
                out.append(b)
        return out

    def open_bundle(self, chat_id: int):
        """Последняя пачка этого чата, куда ещё можно дописывать (сессия не выбрана)."""
        cands = [b for b in self.all() if b.chat_id == chat_id and b.status in OPEN]
        return max(cands, key=lambda b: b.created) if cands else None

    def enqueue(self, b) -> None:
        b.status = "queued"
        self.save(b)
        open(os.path.join(self.root, "queue", b.id), "w").close()

    def unqueue(self, bid: str) -> None:
        try:
            os.remove(os.path.join(self.root, "queue", bid))
        except FileNotFoundError:
            pass

    # ---------- от Мака ----------
    def results(self) -> list:
        d = os.path.join(self.root, "results")
        out = []
        for name in sorted(os.listdir(d)):
            if name.endswith(".json"):
                r = _read(os.path.join(d, name), None)
                if r and r.get("id"):
                    out.append(r)
        return out

    def drop_result(self, bid: str) -> None:
        try:
            os.remove(os.path.join(self.root, "results", bid + ".json"))
        except FileNotFoundError:
            pass

    def sessions(self) -> list:
        return list(_read(os.path.join(self.root, "sessions.json"), {}).get("sessions") or [])

    def mac_seen(self) -> float:
        return float(_read(os.path.join(self.root, "mac.json"), {}).get("seen") or 0)

    # ---------- уборка ----------
    def cleanup(self, now: Optional[float] = None, keep: int = DONE_KEEP) -> list:
        now = now or time.time()
        gone = []
        for b in self.all():
            age = now - b.updated
            if (b.status in ("delivered", "cancelled") and age > keep) or (b.status not in ("queued",)
                                                                           and age > STALE_KEEP):
                shutil.rmtree(self.bundle_dir(b.id), ignore_errors=True)
                self.unqueue(b.id)
                gone.append(b.id)
        return gone
