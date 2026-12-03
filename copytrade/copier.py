"""Логика копирования: событие Раста → ордера на нашей бирже.

- Позиция = пара (монета, сторона). У Раста и у Никиты hedge-режим: LONG и SHORT по BTC — две независимые
  позиции, и копии у них независимые.
- Бот управляет только позициями из self.syms: открытыми им самим или взятыми по кнопке «Вести как копию».
  Остальные позиции Никиты сам не трогает и копию поверх своей позиции в ту же сторону не открывает.
- Своя позиция Никиты по монете, в которую входит Раст:
  · в ту же сторону — «Вести как копию»: размер остаётся, дальше сокращения/закрытие/доливки/TP-SL за Растом;
  · во встречную — «Закрыть её и войти» (+ «Войти, её оставить» на hedge-счёте). Автомат в таких случаях
    сам не входит — только кнопкой.
- Режим подтверждений (auto=False, по умолчанию): на каждое действие Раста — сообщение «Делаем / Не делаем».
  «Делаем» приводит копию к его ТЕКУЩЕЙ позиции (а не к той, что была в момент сообщения).
- Автомат (auto=True): монеты из auto_symbols («*» — все) и уже подтверждённые копии ведутся сразу; новые монеты — кнопкой.
- Позиция Раста без копии (отказался или пропустил): каждое его действие по ней приходит с кнопкой «Войти»,
  и войти можно из /copy в любой момент. Посреди позиции бот сам не входит даже в автомате.
- В сообщениях о его открытой позиции — его текущий PnL по живой цене BingX (как в его панели: $ и % от маржи).
- Объём: его объём × k, где k считает App в момент сделки (наш баланс / его баланс × множитель).
  Добавка: его добавка × текущий k. Сокращение: наш объём уменьшается в той же доле, что у него.
- Если наша позиция разошлась с ожидаемой (сработал наш стоп, ручное вмешательство), она «отцеплена»:
  бот её больше не трогает, пока Раст её не закроет; тогда снимает с учёта, ничего не закрывая.
- Ликвидация копии (изолированная маржа) — всегда дальше её стопа (copytrade.margin, 04.12): плечо при входе
  считается от стопа Раста; стоп сдвинули за ликвидацию — бот доливает маржу; копия без стопа дольше 2 мин —
  аварийный SL (убыток ≤ 15% капитала). Предохранитель App (просадка) ставит blocked: новые копии и доливки
  автоматом не открываются, открытые ведутся как обычно.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from copytrade import margin as mg
from copytrade.exchange import PartialStops
from copytrade.model import Event, Msg, Pos
from copytrade.sizing import fit_margin, floor_step

log = logging.getLogger("copier.core")
OFFER_TTL = 60 * 60


@dataclass
class SymState:
    side: Optional[str] = None
    expected: float = 0.0          # наш объём
    detached: bool = False
    stop_ids: list = field(default_factory=list)
    his_size: float = 0.0          # его объём на момент последней синхронизации
    tp: Optional[float] = None     # выставленные у нас стопы
    sl: Optional[float] = None
    no_add: bool = False           # доливки Раста по этой копии не повторяем (сокращения и закрытие — да)
    sl_tighten: bool = False       # SL только подтягиваем к цене: отодвинул или убрал Раст — наш остаётся
    emergency: bool = False        # sl — аварийный стоп бота (у Раста стопа не было), не его


@dataclass
class Offer:
    id: str
    kind: str            # "sync" — привести копию к его позиции; "close" — закрыть копию (нет → оставить себе);
    #                      "adopt" — вести свою позицию Никиты как копию
    key: tuple           # (symbol, side)
    created: float
    flip: Optional[str] = None     # «да» сначала закрывает свою встречную позицию Никиты этой стороны


def fmt(v: Optional[float]) -> str:
    """Цена/объём для сообщений: от 1 — до 4 знаков после точки; дешёвые монеты — 4 значащие цифры после нулей
    (STRK 0.04002, а не «0.04»: 04.12 цены входа/лимиток STRK в сообщениях теряли последний знак)."""
    if v is None:
        return "—"
    dec = 4 if v == 0 or abs(v) >= 1 else min(12, 3 - math.floor(math.log10(abs(v))) + 1)
    return f"{v:,.{dec}f}".rstrip("0").rstrip(".").replace(",", " ")


def usd(amount: Optional[float], price: Optional[float]) -> str:
    """Номинал в долларах: «~$23 587»."""
    if not amount or not price:
        return ""
    return f"~${amount * price:,.0f}".replace(",", " ")


def qty(raw: str, amount: float, price: Optional[float]) -> str:
    """«0.4 BTC (~$23 587)»."""
    d = usd(amount, price)
    return f"{fmt(amount)} {raw[:-4]}" + (f" ({d})" if d else "")


def his_pnl(p: Pos, px: Optional[float]):
    """Нереализованный PnL Раста по цене px: ($, %) — как в его панели OKX, без комиссий.
    OKX считает % от начальной маржи (номинал / плечо), а не от поля Margin: Раст доливает маржу в позицию
    (25.11: Margin 662.70 при начальной 463.23 → панель показывала 18.25%, а не 12.76%)."""
    if not (px and p.avg and p.size):
        return None
    v = (px - p.avg) * p.size * (1 if p.side == "long" else -1)
    base = p.size * p.avg / p.leverage if p.leverage else p.margin
    return v, (v / base * 100 if base else None)


def pnl_str(v: float, pct: Optional[float] = None) -> str:
    """«+$172 (+46.6%)», «-$5.00»."""
    a = abs(v)
    num = f"{a:,.0f}".replace(",", " ") if a >= 10 else f"{a:.2f}"
    out = f"{'+' if v >= 0 else '-'}${num}"
    if pct is not None:
        out += f" ({'+' if pct >= 0 else '-'}{abs(pct):.1f}%)"
    return out


def desc(p: Pos) -> str:
    lev = f" ({p.leverage}x)" if p.leverage else ""
    stops = f", TP {fmt(p.tp)} / SL {fmt(p.sl)}" if p.tpsl_known and (p.tp or p.sl) else ""
    return f"{p.side.upper()} {p.symbol} {qty(p.symbol, p.size, p.avg)} по {fmt(p.avg)}{lev}{stops}"


def other(side: str) -> str:
    return "short" if side == "long" else "long"


def own_desc(raw: str, o: dict, px: Optional[float]) -> str:
    """«свой SHORT BTCUSDT 0.05 BTC (~$2 935), вход 59 100, твой PnL -$20»."""
    out = f"свой {o['side'].upper()} {raw} {qty(raw, o['amount'], px)}"
    if o.get("entry"):
        out += f", вход {fmt(o['entry'])}"
    if o.get("pnl") is not None:
        out += f", твой PnL {pnl_str(o['pnl'])}"
    return out


def kname(key: tuple) -> str:
    return f"{key[1].upper()} {key[0]}"


def key_str(key: tuple) -> str:
    return f"{key[0]}:{key[1]}"


NO_STOP_YET = ("⚠️ {} — копия пока БЕЗ СТОПА: {why}. Поставлю, как только прочитаю его стоп; если нужно "
               "сразу — /copy_sl <цена>.")
LEV_TTL = 600          # с; плечо на (монету, сторону) не переставляем чаще — вдруг Никита менял его руками
NAKED_AFTER = 120      # с; копия без стоп-ордеров дольше — громкое предупреждение (один раз, пока стопов нет)
EMERGENCY_AFTER = 120  # с; копия без SL дольше — аварийный стоп бота (copytrade.margin.emergency_sl)
GUARD_WARN_EVERY = 600  # с; не смог долить маржу — повторное предупреждение по той же копии не чаще
# Поздний вход (04.12: подтверждение через 36 с — вход на 4% хуже Раста): цена хуже его средней больше чем на
# ENTRY_TOL — не по рынку, а лимиткой по его цене; ждём до ENTRY_WAIT или пока он не закроет. Порог не меньше 1%:
# лимитка исполняется в основном, когда цена вернулась против Раста (его неудачные сделки), а на быстрых удачных
# не исполняется — при малом пороге копировали бы в основном убыточные.
ENTRY_TOL = 0.01
ENTRY_WAIT = 15 * 60


def no_stop_reason(p: Optional[Pos]) -> str:
    if p is not None and p.tpsl_known and not (p.tp or p.sl):
        return "у Раста по этой позиции стопов нет"
    return "строку TP/SL Раста ещё не прочитал"


class Copier:
    def __init__(self, adapter, default_leverage: int = 10, margin_frac: float = 0.95, max_leverage: int = 125,
                 auto_symbols=("BTCUSDT",)):
        self.ex = adapter
        self.default_leverage = default_leverage
        self.max_leverage = max_leverage
        self.margin_frac = margin_frac
        self._lev_set: dict = {}       # (биржевой символ, сторона) -> (плечо, когда ставили)
        self.auto_symbols = set(auto_symbols)
        self.syms: dict = {}           # (symbol, side) -> SymState (только наши копии)
        self.offers: dict = {}         # id -> Offer
        self._naked: dict = {}         # (symbol, side) -> с какого момента копия без стоп-ордеров; None — уже предупредил
        self._nosl: dict = {}          # (symbol, side) -> с какого момента у копии нет SL (для аварийного стопа)
        self._guard_warned: dict = {}  # (symbol, side) -> когда предупреждал, что долить маржу не смог
        self.blocked: Optional[str] = None   # предохранитель: почему автомат не открывает новые копии и не доливает
        self.pending: dict = {}        # (symbol, side) -> лимитка на вход по цене Раста: {oid, amount, px, until, his_size, lev}
        self.entry_tol: Optional[float] = ENTRY_TOL   # None — всегда по рынку

    def _tag(self) -> str:
        return {"paper": "[тест] ", "demo": "[демо] "}.get(self.ex.name, "")

    def _m(self, text: str, buttons=()) -> Msg:
        return Msg(self._tag() + text, tuple(buttons))

    def is_auto(self, symbol: str) -> bool:
        """Монета копируется автоматом сама: из списка auto_symbols или все («*»)."""
        return "*" in self.auto_symbols or symbol in self.auto_symbols

    def managed(self, key: tuple) -> bool:
        st = self.syms.get(key)
        return st is not None and not st.detached

    def naked_alerts(self, rast: dict, now: float, after: float = NAKED_AFTER) -> list:
        """Копии без стоп-ордеров дольше after секунд → по одному громкому предупреждению на копию. Снова
        предупредит, только если стопы появятся и опять пропадут."""
        msgs = []
        for key, st in self.syms.items():
            if st.detached or st.expected <= 0 or st.stop_ids:
                self._naked.pop(key, None)
                continue
            since = self._naked.setdefault(key, now)
            if since is None or now - since < after:
                continue
            self._naked[key] = None
            msgs.append(self._m(f"🚨 {kname(key)}: твоя копия {fmt(st.expected)} БЕЗ СТОПА уже "
                                f"{max(1, int(now - since) // 60)} мин — {no_stop_reason(rast.get(key))}. "
                                f"Поставь стоп сам: /copy_sl <цена>."))
        for key in [k for k in self._naked if k not in self.syms]:
            del self._naked[key]
        return msgs

    # ---------- сохранение ----------
    def dump(self) -> dict:
        """Наши копии — для сохранения на диск: после перезапуска бот должен помнить, что открывал он."""
        out = self._dump_syms()
        if self.pending:
            out["_pending"] = {key_str(k): v for k, v in self.pending.items()}
        return out

    def _dump_syms(self) -> dict:
        return {key_str(k): {"side": st.side, "expected": st.expected, "detached": st.detached,
                             "stop_ids": list(st.stop_ids), "his_size": st.his_size, "tp": st.tp, "sl": st.sl,
                             "no_add": st.no_add, "sl_tighten": st.sl_tighten, "emergency": st.emergency}
                for k, st in self.syms.items()}

    def restore(self, data: dict) -> None:
        self.syms = {}
        data = dict(data or {})
        self.pending = {}
        for ks, v in (data.pop("_pending", None) or {}).items():
            raw, _, side = ks.partition(":")
            self.pending[(raw, side)] = v
        for ks, v in data.items():
            raw, _, side = ks.partition(":")
            side = side or v.get("side")
            self.syms[(raw, side)] = SymState(side, float(v.get("expected", 0)), bool(v.get("detached")),
                                              list(v.get("stop_ids") or []), float(v.get("his_size") or 0),
                                              v.get("tp"), v.get("sl"), bool(v.get("no_add")),
                                              bool(v.get("sl_tighten")), bool(v.get("emergency")))

    def set_guard(self, key: tuple, no_add: Optional[bool] = None, sl_tighten: Optional[bool] = None) -> list:
        """Защита конкретной копии: не доливать за Растом / SL только подтягивать."""
        st = self.syms.get(key)
        if not self.managed(key):
            return [self._m(f"Копии {kname(key)} сейчас нет — настраивать нечего.")]
        if no_add is not None:
            st.no_add = bool(no_add)
        if sl_tighten is not None:
            st.sl_tighten = bool(sl_tighten)
        adds = ("доливки Раста НЕ повторяю (сокращения и закрытие — повторяю)" if st.no_add
                else "доливки Раста повторяю")
        stop = (f"SL только подтягиваю: Раст подвинет ближе к цене — подвину, отодвинет или уберёт — "
                f"мой остаётся на {fmt(st.sl)}" if st.sl_tighten else "SL — за Растом, куда бы он его ни ставил")
        return [self._m(f"🛡 {kname(key)} {fmt(st.expected)}: {adds}; {stop}.")]

    async def set_sl(self, key: tuple, sl: float) -> list:
        """Свой SL для копии по команде Никиты: ставлю на весь объём и дальше только подтягиваю за Растом."""
        st, info = self.syms.get(key), self.ex.market(key[0])
        if not self.managed(key) or info is None:
            return [self._m(f"Копии {kname(key)} сейчас нет — ставить SL не на что.")]
        try:
            px = await self.ex.price(info.symbol)
        except Exception as e:
            return [self._m(f"ОШИБКА: не получил цену {key[0]}: {e}. SL не трогал.")]
        if (st.side == "long" and sl >= px) or (st.side == "short" and sl <= px):
            return [self._m(f"SL {fmt(sl)} по ту сторону цены {fmt(px)} для {st.side.upper()} — сработал бы сразу. "
                            f"Не ставлю, SL остаётся {fmt(st.sl)}.")]
        try:
            drift = await self._check_drift(key, info)
            if drift:
                return [self._m(drift if drift != "detached" else f"{kname(key)} отцеплена — не трогаю.")]
            # новый SL → снять старые → TP заново (вторую тейк-лимитку при живой первой BingX не берёт)
            st.stop_ids = await self.ex.replace_stops(info.symbol, st.side, st.expected, st.tp, sl, st.stop_ids,
                                                      old_tp=st.tp)
            st.sl, st.sl_tighten, st.emergency = sl, True, False
        except PartialStops as e:
            st.stop_ids, st.sl, st.sl_tighten, tp_was = e.ids, sl, True, st.tp
            st.tp = None
            return [self._m(f"🛡 SL {kname(key)} → {fmt(sl)} стоит, а TP {fmt(tp_was)} лимиткой не встал ({e.error}).")]
        except Exception as e:
            log.exception("set_sl %s", key)
            return [self._m(f"ОШИБКА при установке SL {kname(key)}: {e}")]
        return [self._m(f"🛡 SL {kname(key)} → {fmt(sl)} на весь объём {fmt(st.expected)} (TP {fmt(st.tp)}). "
                        f"Дальше только подтягиваю: Раст подвинет стоп ближе к цене — подвину, "
                        f"отодвинет или уберёт — останется {fmt(sl)}.")] + await self._guard(key)

    # ---------- предложения ----------
    def _offer(self, kind: str, key: tuple, text: str, yes="Делаем", no="Не делаем", keep: Optional[str] = None,
               flip: Optional[str] = None) -> Msg:
        self._drop_offers(key)                 # по позиции живо только последнее предложение
        o = Offer(uuid.uuid4().hex[:10], kind, key, time.time(), flip)
        self.offers[o.id] = o
        btns = [("✅ " + yes, f"copy:offer:{o.id}:yes")]
        if keep:
            btns.append((keep, f"copy:offer:{o.id}:keep"))
        btns.append(("✖️ " + no, f"copy:offer:{o.id}:no"))
        return self._m(text + "\n(кнопки действуют 60 мин; считаю по его позиции на момент нажатия)", btns)

    def _drop_offers(self, key: tuple) -> None:
        for oid in [o.id for o in self.offers.values() if o.key == key]:
            self.offers.pop(oid, None)

    async def answer_offer(self, oid: str, yes: bool, rast: dict, k: Optional[float],
                           choice: Optional[str] = None) -> list:
        """Ответ на кнопку. rast — текущие подтверждённые позиции Раста ((symbol, side) -> Pos).
        choice: yes | keep (войти, свою встречную оставить) | no."""
        choice = choice or ("yes" if yes else "no")
        o = self.offers.pop(oid, None)
        if o is None or time.time() - o.created > OFFER_TTL:
            return [self._m("Это предложение уже неактуально (есть более новое или прошло 60 мин).")]
        if choice == "no":
            if o.kind == "close":
                self.syms.pop(o.key, None)
                return [self._m(f"Ок, {kname(o.key)} оставляю тебе, больше её не трогаю.")]
            if o.kind == "adopt":
                return [self._m(f"Ок, твой {kname(o.key)} не трогаю.")]
            return [self._m(f"Ок, по {kname(o.key)} ничего не делаю. Если Раст что-то поменяет в ней — "
                            f"снова предложу войти; войти раньше — /copy.")]
        if o.kind == "adopt":
            out = await self._adopt(o.key, rast.get(o.key))
        else:
            out = []
            if o.flip and choice == "yes":
                closed, ok = await self._close_own(o.key[0], o.flip)
                out += closed
                if not ok:
                    return self._done(out)
            out += await self._sync(o.key, rast.get(o.key), k)
        return self._done(out)

    def _done(self, msgs: list) -> list:
        return [self._m(("❌ " if "ОШИБКА" in m.text else "✅ Готово: ") + m.text[len(self._tag()):], m.buttons)
                for m in msgs]

    def _step(self, raw: str) -> float:
        info = self.ex.market(raw)
        return info.step if info else 0.0001

    async def _live_px(self, p: Pos) -> Optional[float]:
        """Текущая цена с BingX; не получилось — mark с его панели."""
        info = self.ex.market(p.symbol)
        if info is not None:
            try:
                return float(await self.ex.price(info.symbol))
            except Exception as e:
                log.warning("price %s: %r", p.symbol, e)
        return p.mark

    @staticmethod
    def _pnl_line(p: Pos, px: Optional[float]) -> str:
        r = his_pnl(p, px)
        return f"PnL Раста сейчас: {pnl_str(*r)} при цене {fmt(px)}" if r else ""

    async def _pnl_text(self, p: Pos) -> str:
        """«PnL Раста сейчас: …» отдельной строкой (или пусто, если цены нет)."""
        line = self._pnl_line(p, await self._live_px(p))
        return f"\n{line}" if line else ""

    async def _result_text(self, p: Pos) -> str:
        """Итог закрытой позиции по текущей цене (≈ цене закрытия: событие приходит через секунды)."""
        r = his_pnl(p, await self._live_px(p))
        return f" Результат у него ~{pnl_str(*r)}." if r else ""

    # ---------- вход в его позицию и свои позиции Никиты ----------
    async def _own(self, raw: str) -> dict:
        """Позиции Никиты по монете, которые бот не ведёт: сторона -> {side, amount, entry, pnl}."""
        info = self.ex.market(raw)
        if info is None:
            return {}
        try:
            ps = await self.ex.open_positions(info.symbol)
        except Exception as e:
            log.warning("positions %s: %r", raw, e)
            return {}
        return {p["side"]: p for p in ps if p.get("side") in ("long", "short") and not self.managed((raw, p["side"]))}

    def _conflict(self, key: tuple, his: Pos, k: Optional[float], body: str, own: dict, px: Optional[float],
                  auto: bool) -> Optional[Msg]:
        """У Никиты своя позиция по этой монете: в ту же сторону — «Вести как копию», во встречную — «Закрыть и войти»."""
        raw, side = key
        if side in own:
            return self._offer("adopt", key,
                               f"⚠️ {body}\nУ тебя уже открыт {own_desc(raw, own[side], px)} — в ту же сторону, "
                               f"копию поверх не открываю.\nВести твой {side.upper()} как копию? Размер оставлю "
                               f"{fmt(own[side]['amount'])}, дальше повторяю за Растом: сократит — сокращу в той же доле, "
                               f"закроет — закрою, доливки (его × k) и TP/SL — тоже.",
                               yes="Вести как копию", no="Не трогать")
        opp = other(side)
        if opp in own:
            S, O = side.upper(), opp.upper()
            note = "\nАвтомат сам не входит, пока у тебя открыта встречная позиция." if auto else ""
            return self._offer("sync", key,
                               f"⚠️ {body}\nА у тебя открыт {own_desc(raw, own[opp], px)}.{note}\n"
                               f"Закрыть твой {O} по рынку и войти в {S}? {self._estimate(his, k, px)}.",
                               yes=f"Закрыть {O} и войти в {S}", no="Ничего",
                               keep=f"Войти, {O} оставить" if self.ex.hedged else None, flip=opp)
        return None

    async def _entry(self, key: tuple, his: Pos, k: Optional[float], head: str, px: Optional[float] = None,
                     show_his: bool = True, ask: str = "Войти по рынку?", yes="Войти", no="Не входить") -> list:
        """Предложение войти в его текущую позицию (с проверкой своих позиций Никиты по монете)."""
        if self.ex.market(key[0]) is None:            # 03.12: BZ (нефть, TradFi BitBase) — на BingX такой пары нет
            return [self._m(f"{head}\n{key[0]} на BingX нет — копировать нечем, только сообщаю.")]
        px = px or await self._live_px(his)
        pnl = self._pnl_line(his, px)
        body = head + (f"\nСейчас у него: {desc(his)}" if show_his else "") + (f"\n{pnl}" if pnl else "")
        c = self._conflict(key, his, k, body, await self._own(key[0]), px, False)
        if c:
            return [c]
        st = self.syms.get(key)
        if st is not None and st.detached:           # своей позиции на этой стороне уже нет — учёт отцепленной не нужен
            self.syms.pop(key, None)
        return [self._offer("sync", key, body + f"\n{ask} {self._estimate(his, k, px)}.", yes=yes, no=no)]

    async def offer_entry(self, key: tuple, his: Optional[Pos], k: Optional[float]) -> list:
        """Кнопка «Войти» из /copy: предложение войти в его текущую позицию."""
        if his is None:
            return [self._m(f"У Раста сейчас нет {kname(key)} — входить не во что.")]
        if self.managed(key):
            return [self._m(f"{kname(key)}: копия уже есть ({fmt(self.syms[key].expected)}).")]
        return await self._entry(key, his, k, f"{kname(key)} — у тебя копии нет.")

    async def _adopt(self, key: tuple, his: Optional[Pos]) -> list:
        """Своя позиция Никиты становится копией: размер как есть, дальше — за Растом."""
        raw, side = key
        info = self.ex.market(raw)
        if his is None or info is None:
            return [self._m(f"У Раста уже нет {kname(key)} — твою позицию не трогаю.")]
        try:
            s_, amt = await self.ex.position(info.symbol, side)
            px = await self.ex.price(info.symbol)
        except Exception as e:
            log.exception("adopt %s", key)
            return [self._m(f"ОШИБКА: не получил твою позицию {kname(key)}: {e}")]
        if s_ != side or amt <= 0:
            return [self._m(f"Твоего {kname(key)} уже нет — брать нечего.")]
        old = self.syms.get(key)
        if old is not None and old.stop_ids:          # стопы прежней (отцепленной) копии больше не нужны
            try:
                await self.ex.cancel_stops(info.symbol, old.stop_ids)
            except Exception as e:
                log.warning("cancel old stops %s: %r", key, e)
        self.syms[key] = SymState(side, amt, his_size=his.size)
        msgs = [self._m(f"веду твой {kname(key)} {qty(raw, amt, px)} как копию его {fmt(his.size)}: "
                        f"сократит — сокращу в той же доле, закроет — закрою, доливки и TP/SL — за ним.")]
        if his.tpsl_known and (his.tp or his.sl):
            stops = await self._tpsl(his)
            if stops and "ОШИБКА" not in stops[0].text:
                stops = [self._m(stops[0].text[len(self._tag()):] + ". Если по ней стояли твои TP/SL — сними их, "
                                                                     "чтобы не было двойных.")]
            msgs += stops
        else:
            msgs.append(self._m(NO_STOP_YET.format(kname(key), why=no_stop_reason(his))))
        return msgs

    async def _close_own(self, raw: str, side: str):
        """Закрыть свою встречную позицию Никиты перед входом (только по его кнопке). → (сообщения, удалось ли)."""
        info = self.ex.market(raw)
        name = f"{side.upper()} {raw}"
        try:
            s_, amt = await self.ex.position(info.symbol, side)
            if s_ != side or amt <= 0:
                return [self._m(f"твоего {name} уже нет — просто вхожу.")], True
            fill = await self.ex.market_order(info.symbol, "sell" if side == "long" else "buy", amt, True, side)
        except Exception as e:
            log.exception("close own %s %s", raw, side)
            return [self._m(f"ОШИБКА закрытия твоего {name}: {e}. Не вхожу.")], False
        st = self.syms.get((raw, side))
        if st is not None and st.detached:
            self.syms.pop((raw, side), None)
        return [self._m(f"закрыл твой {side.upper()} {qty(raw, amt, fill)} по ~{fmt(fill)}")], True

    def _estimate(self, p: Pos, k: Optional[float], px: Optional[float] = None) -> str:
        if not k:
            return "объём посчитаю в момент нажатия"
        amt = floor_step(p.size * k, self._step(p.symbol))
        px = px or p.mark or p.avg
        lev = self._lev(p, px)
        margin = (", маржа ~$" + f"{amt * px / lev:,.0f}".replace(",", " ") + f" при {lev}x") if px else ""
        return f"у тебя будет {p.side.upper()} {qty(p.symbol, amt, px)}{margin} (k={k:.3f})"

    # ---------- события ----------
    async def _gone_on_exchange(self, key: tuple) -> bool:
        """Копии на бирже уже нет (сработал её стоп/тейк или Никита закрыл руками). Ошибка запроса — «не знаю»."""
        info = self.ex.market(key[0])
        if info is None:
            return False
        try:
            _, amt = await self.ex.position(info.symbol, key[1])
        except Exception as e:
            log.warning("position %s: %r", key, e)
            return False
        return amt < info.min_amount

    async def on_event(self, ev: Event, k: Optional[float], auto: bool = True) -> list:
        key = ev.key
        s, a, b = ev.symbol, ev.before, ev.after
        pre = []
        # закрытие в автомате не проверяем заранее (+0.4 с): _close сам видит, что закрывать нечего
        check = ev.kind == "open" or (ev.kind == "close" and not auto)
        if check and self.managed(key) and await self._gone_on_exchange(key):
            # 03.12: копию закрыли руками раньше Раста — без этого бот предлагал закрыть пустое, а следующий его
            # вход в ту же сторону принял бы за «копия разошлась» и не скопировал
            self.syms.pop(key, None)
            self._drop_offers(key)
            note = f"Твоя копия {kname(key)} на бирже уже закрыта (стоп, тейк или вручную) — убрал её из учёта."
            if ev.kind == "close":
                return [self._m(f"Раст закрыл {kname(key)}.{await self._result_text(a)} {note}")]
            pre = [self._m(note)]
        return pre + await self._on_event(ev, k, auto)

    async def _on_event(self, ev: Event, k: Optional[float], auto: bool) -> list:
        key = ev.key
        s, a, b = ev.symbol, ev.before, ev.after
        if key in self.pending and key not in self.syms:
            if ev.kind == "close":
                return await self._finish_pending(key, None, k, f"Раст закрыл {kname(key)} до исполнения лимитки")
            return []                     # TP/SL и объём применю при исполнении (по его позиции на тот момент)
        st = self.syms.get(key)
        if ev.kind == "close" and (st is None or st.detached):
            self._drop_offers(key)
            res = await self._result_text(a)
            if st is not None:
                self.syms.pop(key, None)
                return [self._m(f"Раст закрыл {kname(key)}.{res} Твою позицию не трогаю (она была отцеплена).")]
            return [self._m(f"Раст закрыл {desc(a)} — её не копировали.{res}")]
        if ev.kind in ("increase", "decrease", "tpsl") and not self.managed(key):
            px = await self._live_px(b)
            what = (f"переставил {kname(key)}: TP {fmt(b.tp)} / SL {fmt(b.sl)}" if ev.kind == "tpsl"
                    else f"{'добавил' if ev.kind == 'increase' else 'сократил'} {kname(key)}: "
                         f"{qty(s, a.size, px)} → {qty(s, b.size, px)}")
            tail = " У тебя копии нет." if st is None else " Твоя позиция отцеплена."
            return await self._entry(key, b, k, f"Раст {what}.{tail}", px)
        if ev.kind == "open" and not self.managed(key):
            own = await self._own(s)
            if own:
                px = await self._live_px(b)
                return [self._conflict(key, b, k, f"Раст открыл {desc(b)}.", own, px, auto)]
        if ev.kind == "increase" and self.managed(key) and st.no_add:     # доливки выключены — просто сообщаю
            self._drop_offers(key)
            return await self._sync(key, b, k)
        if auto and (self.is_auto(s) or self.managed(key)):
            self._drop_offers(key)
            if ev.kind == "tpsl":
                return await self._tpsl(b)
            return await self._sync(key, b, k, grow=not self.blocked)
        # подтверждение
        if ev.kind == "open":
            note = "" if self.is_auto(s) else "\nЭто не BTC — только по подтверждению."
            return [self._offer("sync", key, f"Раст открыл {desc(b)}.{note}\nКопируем? {self._estimate(b, k)}.")]
        if ev.kind == "close":
            return [self._offer("close", key, f"Раст закрыл {kname(key)}.{await self._result_text(a)} "
                                              f"Закрыть твою копию "
                                              f"({qty(s, st.expected, a.mark or a.avg)}) по рынку?",
                                no="Оставить себе")]
        if ev.kind in ("increase", "decrease"):
            verb = "добавил" if ev.kind == "increase" else "сократил"
            if ev.kind == "increase":
                after = st.expected + floor_step((b.size - st.his_size) * (k or 0), self._step(s))
            else:
                after = floor_step(st.expected * b.size / st.his_size, self._step(s)) if st.his_size else st.expected
            px = await self._live_px(b)
            pnl = self._pnl_line(b, px)
            return [self._offer("sync", key, f"Раст {verb} {kname(key)}: {qty(s, a.size, px)} → {qty(s, b.size, px)}."
                                             + (f"\n{pnl}" if pnl else "") + "\n"
                                             f"Делаем? Твоя копия станет ~{qty(s, after, px)} "
                                             f"(сейчас {qty(s, st.expected, px)}).")]
        if ev.kind == "tpsl":
            return [self._offer("sync", key, f"Раст переставил {kname(key)}: TP {fmt(b.tp)} / SL {fmt(b.sl)}."
                                             f"{await self._pnl_text(b)}\nПереставить у тебя так же?")]
        return []

    async def resync(self, rast: dict, k: Optional[float], reason: str, auto: bool = False) -> list:
        """Сверка после паузы/старта: что у Раста, что у нас; по расхождениям — предложения с кнопками."""
        msgs, lines = [], []
        for key in list(self.syms):
            st = self.syms[key]
            info = self.ex.market(key[0])
            if st.detached or info is None:
                continue
            side, amt = await self.ex.position(info.symbol, st.side)
            if side != st.side or abs(amt - st.expected) > info.step * 1.5:
                self.syms.pop(key, None)
                lines.append(f"{kname(key)}: у тебя {fmt(amt)} вместо {fmt(st.expected)} — считаю твоей, не трогаю.")
        for key, p in rast.items():
            if key in self.pending and key not in self.syms:
                pd = self.pending[key]
                lines.append(f"{kname(key)}: жду лимитку на вход по {fmt(pd['px'])}.")
                continue
            if self.managed(key):
                st = self.syms[key]
                lines.append(f"{kname(key)}: копия на месте ({fmt(st.expected)}), продолжаю вести.")
                if p.tpsl_known and ((p.tp, p.sl) != (st.tp, st.sl) or ((p.tp or p.sl) and not st.stop_ids)):
                    # стопы Раста не совпали с копией (например, его SL раньше не читался) — сразу за ним
                    if auto:
                        msgs += await self._tpsl(p)
                    else:
                        msgs.append(self._offer("sync", key, f"У Раста по {kname(key)} TP {fmt(p.tp)} / SL {fmt(p.sl)}, "
                                                             f"у твоей копии TP {fmt(st.tp)} / SL {fmt(st.sl)}. "
                                                             f"Поставить как у него?"))
            else:
                msgs += await self._entry(key, p, k, f"У Раста открыт {desc(p)}, у тебя копии нет.", show_his=False,
                                          ask="Открыть по рынку?", yes="Открыть", no="Не открывать")
        for key in list(self.syms):
            if self.managed(key) and key not in rast:
                st = self.syms[key]
                msgs.append(self._offer("close", key, f"Раст уже закрыл {kname(key)}, а у тебя копия открыта "
                                                      f"({fmt(st.expected)}). Закрыть?",
                                        yes="Закрыть", no="Оставить себе"))
        if not rast and not self.syms:
            lines.append("Позиций нет ни у Раста, ни у тебя — жду следующую сделку.")
        head = self._m(f"{reason}\n" + "\n".join(lines)) if lines else self._m(reason)
        return [head] + msgs

    async def close_all(self) -> list:
        msgs = []
        for key in list(self.pending):
            msgs += await self._finish_pending(key, None, None, f"Закрываю копии: снимаю лимитку {kname(key)}")
        for key in list(self.syms):
            if self.managed(key):
                msgs += await self._close(key, manual=True)
        return msgs

    # ---------- синхронизация с его текущей позицией ----------
    async def _sync(self, key: tuple, his: Optional[Pos], k: Optional[float], grow: bool = True) -> list:
        """grow=False — предохранитель: новую копию не открывать и не доливать (сокращения, закрытие, стопы — да)."""
        st = self.syms.get(key)
        if st is not None and st.detached:
            if his is None:
                self.syms.pop(key, None)
            return [self._m(f"{kname(key)} отцеплена (ты менял её руками или сработал стоп) — не трогаю.")]
        if his is None:
            if st is None:
                return [self._m(f"У Раста уже нет {kname(key)}, а у тебя копии нет — делать нечего.")]
            return await self._close(key)
        if st is None:
            if key in self.pending:
                pd = self.pending[key]
                return [self._m(f"{kname(key)}: уже стоит лимитка на вход {qty(key[0], pd['amount'], pd['px'])} "
                                f"по {fmt(pd['px'])} — жду исполнения.")]
            if not grow:
                return [self._m(f"⛔ Раст: {desc(his)}\n→ не копирую: {self.blocked}")]
            return await self._open(his, k)
        info = self.ex.market(key[0])
        drift = await self._check_drift(key, info)
        if drift:
            return [] if drift == "detached" else [self._m(drift)]
        msgs = []
        if his.size > st.his_size * 1.0001 and not grow:
            msgs.append(self._m(f"Раст добавил {kname(key)}: {fmt(st.his_size)} → {fmt(his.size)}\n"
                                f"→ не доливаю: {self.blocked}. У тебя остаётся "
                                f"{qty(key[0], st.expected, his.mark or his.avg)}"))
            st.his_size = his.size
        elif his.size > st.his_size * 1.0001 and st.no_add:
            msgs.append(self._m(f"Раст добавил {kname(key)}: {fmt(st.his_size)} → {fmt(his.size)}\n"
                                f"→ не доливаю (для этой позиции доливки выключены), у тебя остаётся "
                                f"{qty(key[0], st.expected, his.mark or his.avg)}"))
            st.his_size = his.size     # дальше сокращения — в той же доле, что у него
        elif his.size > st.his_size * 1.0001:
            msgs += await self._add(key, his, k)
        elif his.size < st.his_size * 0.9999:
            msgs += await self._reduce(key, his)
        if his.tpsl_known and (his.tp, his.sl) != (st.tp, st.sl):
            msgs += await self._tpsl(his, quiet=bool(msgs))
        if not msgs:
            msgs = [self._m(f"{kname(key)}: копия уже совпадает с позицией Раста ({fmt(st.expected)}).")]
        return msgs

    async def _open(self, p: Pos, k: Optional[float]) -> list:
        info = self.ex.market(p.symbol)
        his = f"Раст: {desc(p)}"
        if info is None:
            return [self._m(f"{his}\n→ монеты нет на BingX, пропускаю.")]
        if not k or k <= 0:
            return [self._m(f"{his}\n→ не знаю его баланс, не могу посчитать пропорцию. Пропускаю.")]
        cap = min(p.leverage or self.default_leverage, info.max_leverage, self.max_leverage)
        amount = floor_step(p.size * k, info.step)
        if amount < info.min_amount:
            return [self._m(f"{his}\n→ объём {fmt(p.size * k)} (k={k:.3f}) меньше минимального лота "
                            f"{fmt(info.min_amount)}, пропускаю.")]
        try:
            # своя ручная позиция в ту же сторону (в one-way — в любую) слилась бы с копией: не смешиваем
            # три чтения разом (каждое ~0.3–0.4 с)
            (own_side, own), px, (_, free) = await asyncio.gather(
                self.ex.position(info.symbol, p.side), self.ex.price(info.symbol), self.ex.balance())
            if own > 0:
                return [self._m(f"{his}\n→ у тебя уже есть своя позиция {(own_side or '').upper()} {p.symbol} "
                                f"{fmt(own)}. Копию не открываю, чтобы не смешать с твоей.")]
            lev = self._lev(p, px, cap)
            amount, cut = fit_margin(amount, px, lev, free, info.step, self.margin_frac)
            if amount < info.min_amount:
                return [self._m(f"{his}\n→ не хватает маржи (свободно {fmt(free)} USDT), пропускаю.")]
            await self._prepare(info.symbol, lev, p.side)
            worse = -mg.adverse(p.side, p.avg, px) if p.avg else 0.0
            if self.entry_tol is not None and worse > self.entry_tol and hasattr(self.ex, "limit_order"):
                oid = await self.ex.limit_order(info.symbol, "buy" if p.side == "long" else "sell", amount, p.avg,
                                                p.side)
                key = (p.symbol, p.side)
                self.pending[key] = {"oid": oid, "amount": amount, "px": p.avg, "until": time.time() + ENTRY_WAIT,
                                     "his_size": p.size, "lev": lev}
                return [self._m(f"{his}\n→ цена ушла: сейчас {fmt(px)}, на {worse:.1%} хуже его входа. По рынку не "
                                f"вхожу — поставил лимитку {p.side.upper()} {qty(p.symbol, amount, p.avg)} по его цене "
                                f"{fmt(p.avg)} ({lev}x). Жду до {ENTRY_WAIT // 60} мин или пока Раст не закроет; "
                                f"исполнится — сразу поставлю стопы.")]
            fill = await self.ex.market_order(info.symbol, "buy" if p.side == "long" else "sell", amount, False,
                                              p.side, ref_px=px)
        except Exception as e:
            log.exception("open %s", p.symbol)
            return [self._m(f"{his}\n→ ОШИБКА открытия: {e}")]
        self.syms[(p.symbol, p.side)] = SymState(p.side, amount, his_size=p.size)
        note = " (ужал под маржу)" if cut else ""
        margin = f"{amount * fill / lev:,.0f}".replace(",", " ")
        why_lev = f" — по стопу {fmt(p.sl)}, у Раста {p.leverage}x" if p.leverage and lev < cap else ""
        msgs = [self._m(f"{his}\n→ открыл {p.side.upper()} {qty(p.symbol, amount, fill)} по ~{fmt(fill)} "
                        f"(k={k:.3f}, {lev}x{why_lev}), маржа ~${margin}{note}")]
        if p.tpsl_known and (p.tp or p.sl):
            msgs += await self._tpsl(p, fresh=True)          # только что открыли — сверка с биржей не нужна
        else:
            msgs.append(self._m(NO_STOP_YET.format(kname((p.symbol, p.side)), why=no_stop_reason(p))))
        return msgs

    async def _close(self, key: tuple, manual: bool = False) -> list:
        info = self.ex.market(key[0])
        st = self.syms.get(key)
        if info is None or st is None:
            return []
        head = f"Закрываю копию {kname(key)}" if manual else f"Раст закрыл {kname(key)}"
        try:
            # снять стопы и узнать объём — одновременно (каждое ~0.3–0.4 с), потом закрытие по рынку
            _, (side, amt) = await asyncio.gather(self.ex.cancel_stops(info.symbol, st.stop_ids),
                                                  self.ex.position(info.symbol, st.side))
            fill = None
            if amt > 0:
                fill = await self.ex.market_order(info.symbol, "sell" if side == "long" else "buy", amt, True, side)
        except Exception as e:
            log.exception("close %s", key)
            return [self._m(f"{head}\n→ ОШИБКА закрытия: {e}")]
        self.syms.pop(key, None)
        if amt <= 0:
            return [self._m(f"{head}\n→ у тебя копии уже не было (закрылась стопом?).")]
        return [self._m(f"{head}\n→ закрыл {(side or '').upper()} {qty(key[0], amt, fill)} по ~{fmt(fill)}")]

    async def _check_drift(self, key: tuple, info) -> Optional[str]:
        st = self.syms.get(key)
        if st is None or st.detached:
            return "detached"
        side, amt = await self.ex.position(info.symbol, st.side)
        if side != st.side or abs(amt - st.expected) > info.step * 1.5:
            st.detached = True
            return (f"Твоя копия {kname(key)} разошлась с ожидаемой: на бирже {fmt(amt)} {(side or '').upper()}, "
                    f"ждал {fmt(st.expected)} (сработал стоп или ты поправил руками). "
                    f"Больше её не трогаю, пока Раст её не закроет.")
        return None

    async def _add(self, key: tuple, his: Pos, k: Optional[float]) -> list:
        raw = key[0]
        st, info = self.syms[key], self.ex.market(raw)
        head = f"Раст добавил {kname(key)}: {fmt(st.his_size)} → {fmt(his.size)}"
        if not k or k <= 0:
            return [self._m(f"{head}\n→ не знаю его баланс, добавку пропускаю.")]
        want = (his.size - st.his_size) * k
        add = floor_step(want, info.step)
        if add < info.min_amount:
            st.his_size = his.size
            return [self._m(f"{head}\n→ добавка {fmt(want)} меньше лота, пропускаю.")]
        try:
            px = await self.ex.price(info.symbol)
            _, free = await self.ex.balance()
            lev = min(his.leverage or self.default_leverage, info.max_leverage, self.max_leverage)
            add, cut = fit_margin(add, px, lev, free, info.step, self.margin_frac)
            if add < info.min_amount:
                return [self._m(f"{head}\n→ не хватает маржи на добавку, пропускаю.")]
            fill = await self.ex.market_order(info.symbol, "buy" if st.side == "long" else "sell", add, False, st.side,
                                              ref_px=px)
        except Exception as e:
            log.exception("add %s", key)
            return [self._m(f"{head}\n→ ОШИБКА добавки: {e}")]
        st.expected = round(st.expected + add, 10)
        st.his_size = his.size
        msgs = [self._m(f"{head}\n→ добавил {qty(raw, add, fill)} по ~{fmt(fill)}, "
                        f"теперь {qty(raw, st.expected, fill)}")]
        if st.stop_ids:
            msgs += await self._tpsl(his, quiet=True, force=True)
        return msgs

    async def _reduce(self, key: tuple, his: Pos) -> list:
        raw = key[0]
        st, info = self.syms[key], self.ex.market(raw)
        head = f"Раст сократил {kname(key)}: {fmt(st.his_size)} → {fmt(his.size)}"
        target = floor_step(st.expected * his.size / st.his_size, info.step) if st.his_size else st.expected
        cut_amt = floor_step(st.expected - target, info.step)
        if cut_amt < info.min_amount:
            return [self._m(f"{head}\n→ сокращение {fmt(st.expected - target)} меньше лота, оставляю.")]
        try:
            fill = await self.ex.market_order(info.symbol, "sell" if st.side == "long" else "buy", cut_amt, True,
                                              st.side)
        except Exception as e:
            log.exception("reduce %s", key)
            return [self._m(f"{head}\n→ ОШИБКА сокращения: {e}")]
        st.expected = round(st.expected - cut_amt, 10)
        st.his_size = his.size
        msgs = [self._m(f"{head}\n→ сократил на {qty(raw, cut_amt, fill)} по ~{fmt(fill)}, "
                        f"осталось {qty(raw, st.expected, fill)}")]
        if st.stop_ids:
            msgs += await self._tpsl(his, quiet=True, force=True)
        return msgs

    # ---------- поздний вход лимиткой ----------
    async def poll_pending(self, rast: dict, k: Optional[float], now: Optional[float] = None) -> list:
        """Лимитки на вход: исполнилась — копия со стопами; Раст закрыл или вышло время — снять."""
        now = now or time.time()
        out = []
        for key, pd in list(self.pending.items()):
            if key in self.syms:                      # уже копия (не должно быть) — лимитку не ведём
                self.pending.pop(key, None)
                continue
            info = self.ex.market(key[0])
            if info is None:
                self.pending.pop(key, None)
                continue
            his = rast.get(key)
            try:
                status, filled, avg = await self.ex.order_status(info.symbol, pd["oid"])
            except Exception as e:
                log.warning("pending %s: %r", key, e)
                continue
            if status in ("closed", "filled") or filled >= pd["amount"] - info.step / 2:
                out += await self._finish_pending(key, his, k, None, filled_known=filled, avg=avg)
            elif his is None:
                out += await self._finish_pending(key, None, k, f"Раст закрыл {kname(key)} до исполнения лимитки")
            elif now > pd["until"] or status in ("canceled", "cancelled", "expired", "rejected"):
                out += await self._finish_pending(key, his, k, f"Лимитка {kname(key)} по {fmt(pd['px'])} не "
                                                                f"исполнилась за {ENTRY_WAIT // 60} мин")
        return out

    async def _finish_pending(self, key: tuple, his: Optional[Pos], k: Optional[float], why: Optional[str],
                              filled_known: Optional[float] = None, avg: Optional[float] = None) -> list:
        """Снять лимитку (если why) и взять в копию то, что успело исполниться; Раста уже нет — закрыть это."""
        pd = self.pending.get(key)
        info = self.ex.market(key[0])
        if pd is None or info is None:
            self.pending.pop(key, None)
            return []
        filled = filled_known
        try:
            if why:
                await self.ex.cancel_stops(info.symbol, [pd["oid"]])     # снятие ордера по id, ошибки — в лог
                _, filled, avg = await self.ex.order_status(info.symbol, pd["oid"])
            _, amt = await self.ex.position(info.symbol, key[1])         # что реально стоит на бирже
        except Exception as e:
            log.exception("finish pending %s", key)
            return [self._m(f"⚠️ {kname(key)}: не смог разобраться с лимиткой на вход ({e}) — проверь ордера сам.")]
        self.pending.pop(key, None)
        got = min(amt, filled) if filled else amt
        if got < info.min_amount:
            return [self._m(f"{why}. Снял её — копии нет.")] if why else []
        self.syms[key] = SymState(key[1], got, his_size=pd["his_size"])
        head = (f"{why}; успело исполниться {qty(key[0], got, pd['px'])} — " if why
                else f"✅ Лимитка на вход исполнилась: {key[1].upper()} {key[0]} {qty(key[0], got, pd['px'])} "
                     f"по {fmt(avg or pd['px'])}. ")
        if his is None:
            return [self._m(head + "закрываю.")] + await self._close(key, manual=True)
        msgs = [self._m(head + ("веду как копию." if why else "Ставлю стопы как у Раста."))]
        rest = await self._sync(key, his, k)
        return msgs + [m for m in rest if "копия уже совпадает" not in m.text]

    # ---------- ликвидация против стопа ----------
    def _lev(self, p: Pos, px: Optional[float], cap: Optional[int] = None) -> int:
        """Плечо копии: его плечо (≤ потолков), но не больше, чем позволяет его стоп: ликвидация копии должна
        лечь заметно дальше SL (03.12 копию STRK ликвидировало раньше стопа)."""
        if cap is None:
            info = self.ex.market(p.symbol)
            cap = min(p.leverage or self.default_leverage, info.max_leverage if info else 125, self.max_leverage)
        if p.tpsl_known and p.sl and px:
            return mg.lev_for_sl(p.side, px, p.sl, cap)
        return cap

    async def _margin_info(self, key: tuple) -> Optional[dict]:
        info = self.ex.market(key[0])
        getter = getattr(self.ex, "margin_info", None)
        if info is None or getter is None:
            return None
        return await getter(info.symbol, key[1])

    async def _guard(self, key: tuple) -> list:
        """Ликвидация копии ближе её SL (с запасом) — долить изолированную маржу. Не хватает свободных — долить
        сколько можно и предупредить (не чаще раза в GUARD_WARN_EVERY по копии)."""
        st, info = self.syms.get(key), self.ex.market(key[0])
        if not self.managed(key) or info is None or not st.sl or st.expected <= 0:
            return []
        try:
            mi = await self._margin_info(key)
            if not mi or not mi.get("isolated") or not mi.get("liq") or not mi.get("margin") or not mi.get("entry"):
                return []
            add = mg.topup(st.side, mi["qty"], mi["entry"], mi["margin"], mi["liq"], st.sl)
            if add <= 0:
                self._guard_warned.pop(key, None)
                return []
            _, free = await self.ex.balance()
            amount = min(add, int(max(0.0, free) * 0.95 * 100) / 100)
            warned = self._guard_warned.get(key)
            if amount < 0.01:
                if warned and time.time() - warned < GUARD_WARN_EVERY:
                    return []
                self._guard_warned[key] = time.time()
                return [self._m(f"🚨 {kname(key)}: ликвидация копии {fmt(mi['liq'])} ближе её стопа {fmt(st.sl)}, "
                                f"а свободных средств нет — долить маржу не могу. Освободи баланс или закрой копию: "
                                f"/copy_close.")]
            await self.ex.add_margin(info.symbol, st.side, amount)
            after = await self._margin_info(key) or {}
        except Exception as e:
            log.exception("guard %s", key)
            warned = self._guard_warned.get(key)
            if warned and time.time() - warned < GUARD_WARN_EVERY:
                return []
            self._guard_warned[key] = time.time()
            return [self._m(f"⚠️ {kname(key)}: не смог проверить/долить маржу копии ({e}). Проверь ликвидацию "
                            f"против стопа {fmt(st.sl)} сам.")]
        short = f" Нужно было ${add:.2f}, свободно было только на ${amount:.2f} — следи за ней." if amount < add else ""
        if short:
            self._guard_warned[key] = time.time()
        return [self._m(f"🛡 {kname(key)}: ликвидация копии была {fmt(mi['liq'])} — слишком близко к стопу "
                        f"{fmt(st.sl)}. Долил ${amount:.2f} маржи, ликвидация теперь {fmt(after.get('liq'))}.{short}")]

    async def guard_all(self) -> list:
        """Периодическая сверка всех копий со стопами (фандинг съедает маржу, ручные правки и т.п.)."""
        out = []
        for key in list(self.syms):
            if self.managed(key) and self.syms[key].sl:
                out += await self._guard(key)
        return out

    async def emergency_stops(self, rast: dict, now: float, equity: Optional[float],
                              after: float = EMERGENCY_AFTER) -> list:
        """Копия без SL дольше after секунд (у Раста стопа нет или строка не читается) — аварийный SL бота:
        убыток не больше 15% капитала и не дальше 60% пути до ликвидации. Появится SL Раста — встанет его."""
        out = []
        for key in [k for k in self._nosl if k not in self.syms]:
            del self._nosl[key]
        for key, st in list(self.syms.items()):
            if not self.managed(key) or st.expected <= 0 or st.sl:
                self._nosl.pop(key, None)
                continue
            since = self._nosl.setdefault(key, now)
            if now - since < after or not equity:
                continue
            info = self.ex.market(key[0])
            if info is None:
                continue
            try:
                mi = await self._margin_info(key) or {}
                px = await self.ex.price(info.symbol)
                entry = mi.get("entry") or px
                sl = mg.emergency_sl(st.side, st.expected, entry, equity, mi.get("liq"), px)
                if not sl:
                    continue
                sl = float(f"{sl:.5g}")                   # 5 значащих: биржа округлит до своего шага сама
                st.stop_ids = await self.ex.replace_stops(info.symbol, st.side, st.expected, st.tp, sl, st.stop_ids,
                                                          old_tp=st.tp)
                st.sl, st.emergency = sl, True
            except PartialStops as e:
                st.stop_ids, st.sl, st.emergency, st.tp = e.ids, sl, True, None
            except Exception as e:
                log.exception("emergency %s", key)
                self._nosl[key] = now          # повторю через after секунд
                out.append(self._m(f"🚨 {kname(key)}: у копии нет стопа и аварийный стоп не встал ({e}). "
                                   f"Поставь сам: /copy_sl <цена>."))
                continue
            loss = abs(sl - entry) * st.expected
            out.append(self._m(f"🚨 {kname(key)}: у копии нет стопа уже {int(now - since) // 60 or 1} мин — "
                               f"{no_stop_reason(rast.get(key))}. Поставил аварийный SL {fmt(sl)}: убыток не больше "
                               f"~${loss:,.0f} (≤15% капитала). Поставит Раст свой стоп — переставлю на его."
                               .replace(",", " ")))
            out += await self._guard(key)
        return out

    async def _prepare(self, sym: str, lev: int, side: str) -> None:
        """Плечо ставится раз в LEV_TTL на (монету, сторону): при скальпе это минус 2–3 запроса на каждый вход."""
        key = (sym, side)
        done = self._lev_set.get(key)
        if done and done[0] == lev and time.time() - done[1] < LEV_TTL:
            return
        await self.ex.prepare(sym, lev, side)
        self._lev_set[key] = (lev, time.time())

    async def _tpsl(self, p: Pos, quiet: bool = False, force: bool = False, fresh: bool = False) -> list:
        key = (p.symbol, p.side)
        info = self.ex.market(p.symbol)
        st = self.syms.get(key)
        if info is None or st is None or st.detached or st.expected <= 0:
            return []
        tp, sl = (p.tp, p.sl) if p.tpsl_known else (st.tp, st.sl)
        note = ""
        if sl is None and st.emergency and st.sl:      # у Раста стопа так и нет — аварийный стоп бота остаётся
            sl = st.sl
        if st.sl_tighten and st.sl and (sl is None or (sl < st.sl if st.side == "long" else sl > st.sl)):
            note = (f"{'Раст убрал SL' if sl is None else f'SL Раста — {fmt(sl)}'}, твой SL оставляю "
                    f"на {fmt(st.sl)} (стоп только подтягиваю).")
            sl = st.sl
        if not force and (tp, sl) == (st.tp, st.sl) and st.stop_ids:
            return [self._m(note)] if note and not quiet else []
        try:
            drift = None if fresh else await self._check_drift(key, info)
            if drift:
                return [] if drift == "detached" else [self._m(drift)]
            # новый SL → снять старые → новый TP (стоп есть всё время, тейки-лимитки не конфликтуют)
            st.stop_ids = await self.ex.replace_stops(info.symbol, st.side, st.expected, tp, sl, st.stop_ids,
                                                      old_tp=st.tp)
            if sl != st.sl:
                st.emergency = False
            st.tp, st.sl = tp, sl
        except PartialStops as e:
            log.warning("tpsl %s: %s", key, e)
            st.stop_ids, st.tp, st.sl = e.ids, None, sl
            return [self._m(f"⚠️ {kname(key)}: SL {fmt(sl)} стоит, а TP {fmt(tp)} лимиткой не встал ({e.error}). "
                            f"Если цена уже прошла тейк — позиция могла закрыться им.")]
        except Exception as e:
            log.exception("tpsl %s", key)
            return [self._m(f"ОШИБКА при выставлении TP/SL {kname(key)}: {e}")]
        guard = await self._guard(key)
        if quiet:
            return guard
        return [self._m(f"TP/SL {kname(key)} → TP {fmt(tp)} / SL {fmt(sl)} на весь объём {fmt(st.expected)}"
                        + (f"\n{note}" if note else ""))] + guard
