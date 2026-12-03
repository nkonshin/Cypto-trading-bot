"""Правила Никиты для СВОИХ (ручных) позиций: «когда цена дойдёт до X — переставь мой SL на Y».

Ставит только сам Никита командой /my_sl (бот → copier_data/settings.json → команда own_sl). Копировщик раз в
несколько секунд смотрит последнюю цену BingX; условие выполнено — новый стоп-маркет на весь объём позиции (по
последней цене, как ручные стопы в приложении), затем снимает прежние стопы ЭТОЙ стороны. Тейки (TAKE_PROFIT*,
лимитки) не трогает никогда. Копии бота сюда не относятся — для них /copy_sl.

Направление условия — в сторону прибыли: шорт — «цена ≤ X», лонг — «цена ≥ X». Новый SL обязан лечь по ту сторону
от X, где стоп имеет смысл (шорт: SL > X, лонг: SL < X), иначе он сработал бы сразу.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Optional

from copytrade import shared

log = logging.getLogger("copier.rules")
RULES_FILE = "own_rules.json"
RETRY_WARN_EVERY = 300


def _f(v) -> str:
    return f"{v:,.6g}".replace(",", " ") if v is not None else "—"


def triggered(side: str, price: float, trigger: float) -> bool:
    return price <= trigger if side == "short" else price >= trigger


class OwnRules:
    def __init__(self, adapter, is_managed=lambda key: False):
        self.ex = adapter
        self.is_managed = is_managed
        self.rules: list = list(shared._read(RULES_FILE).get("rules") or [])
        self._warned: dict = {}

    def _save(self) -> None:
        shared._write(RULES_FILE, {"rules": self.rules})

    def describe(self) -> str:
        if not self.rules:
            return "Правил для твоих позиций нет."
        return "\n".join(f"• {r['side'].upper()} {r['symbol']}: цена {'≤' if r['side'] == 'short' else '≥'} "
                         f"{_f(r['trigger'])} → SL {_f(r['sl'])}" for r in self.rules)

    async def add(self, symbol: str, sl: float, trigger: float, side: Optional[str] = None) -> list:
        symbol = symbol.upper()
        if not symbol.endswith("USDT"):
            symbol += "USDT"
        info = self.ex.market(symbol)
        if info is None or not hasattr(self.ex, "move_own_sl"):
            return [f"Правило не поставил: {symbol} нет на BingX или режим без биржи (нужен live/demo)."]
        sides = [side] if side else ["long", "short"]
        found = []
        for s in sides:
            mi = await self.ex.margin_info(info.symbol, s)
            if mi and mi.get("qty"):
                found.append((s, mi))
        if not found:
            return [f"Правило не поставил: твоей позиции {symbol}{' ' + side.upper() if side else ''} на бирже нет."]
        if len(found) > 1:
            return [f"По {symbol} у тебя и LONG, и SHORT — укажи сторону: /my_sl {symbol[:-4]} {sl} {trigger} short"]
        side, mi = found[0]
        if self.is_managed((symbol, side)):
            return [f"{side.upper()} {symbol} — это копия бота, для неё /copy_sl."]
        if (side == "short" and sl <= trigger) or (side == "long" and sl >= trigger):
            return [f"Не ставлю: для {side.upper()} новый SL {_f(sl)} должен быть "
                    f"{'выше' if side == 'short' else 'ниже'} уровня {_f(trigger)}, иначе сработает сразу."]
        self.rules = [r for r in self.rules if (r["symbol"], r["side"]) != (symbol, side)]
        rule = {"id": uuid.uuid4().hex[:8], "symbol": symbol, "side": side, "sl": sl, "trigger": trigger,
                "t": time.time()}
        self.rules.append(rule)
        self._save()
        px = await self.ex.price(info.symbol)
        out = [f"🛡 Правило для твоей позиции {side.upper()} {symbol} ({_f(mi['qty'])} по {_f(mi.get('entry'))}): "
               f"когда цена {'≤' if side == 'short' else '≥'} {_f(trigger)} — переставлю твой SL на {_f(sl)}. "
               f"Тейк не трогаю. Цена сейчас {_f(px)}."]
        out += await self.check(force_price={info.symbol: px})
        return out

    def remove(self, symbol: Optional[str] = None) -> list:
        before = len(self.rules)
        sym = (symbol or "").upper()
        if sym and not sym.endswith("USDT"):
            sym += "USDT"
        self.rules = [r for r in self.rules if sym and r["symbol"] != sym]
        self._save()
        return [f"Снял правил: {before - len(self.rules)}."]

    async def check(self, force_price: Optional[dict] = None) -> list:
        out = []
        for r in list(self.rules):
            info = self.ex.market(r["symbol"])
            if info is None:
                continue
            try:
                px = (force_price or {}).get(info.symbol) or await self.ex.price(info.symbol)
                if not triggered(r["side"], px, r["trigger"]):
                    continue
                mi = await self.ex.margin_info(info.symbol, r["side"])
                if not mi or not mi.get("qty"):
                    self.rules.remove(r)
                    self._save()
                    out.append(f"Твоей позиции {r['side'].upper()} {r['symbol']} уже нет — правило снял.")
                    continue
                if (r["side"] == "short" and px >= r["sl"]) or (r["side"] == "long" and px <= r["sl"]):
                    continue                       # цена уже за новым SL (проскок) — подождём, стоп сработал бы сразу
                res = await self.ex.move_own_sl(info.symbol, r["side"], r["sl"])
            except Exception as e:
                log.exception("own rule %s", r)
                last = self._warned.get(r["id"], 0)
                if time.time() - last > RETRY_WARN_EVERY:
                    self._warned[r["id"]] = time.time()
                    out.append(f"⚠️ Правило {r['side'].upper()} {r['symbol']}: не смог переставить SL ({e}). "
                               f"Повторяю.")
                continue
            self.rules.remove(r)
            self._save()
            old = ", ".join(_f(p) for p in res.get("old_stops") or []) or "не было"
            out.append(f"✅ {r['symbol']}: цена {_f(px)} — переставил SL твоего {r['side'].upper()} "
                       f"{_f(mi['qty'])} на {_f(r['sl'])} (был {old}). Тейк не трогал.")
        return out
