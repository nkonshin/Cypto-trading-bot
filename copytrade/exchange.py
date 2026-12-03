"""Адаптеры биржи: BingX через ccxt (demo/live) и бумажный (режим уведомлений, тесты)."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("copier.exchange")


@dataclass(frozen=True)
class MarketInfo:
    symbol: str          # ccxt: "BTC/USDT:USDT"
    step: float          # шаг объёма в монетах
    min_amount: float
    max_leverage: int = 125


def _close_blocked(e: BaseException) -> bool:
    """BingX: закрывать нечего — объём позиции уже занят другой лимиткой на закрытие."""
    t = str(e)
    return "101212" in t or "Insufficient available amount to close" in t


class PartialStops(Exception):
    """SL встал, TP — нет: ids — то, что стоит на бирже, error — почему не встал TP."""

    def __init__(self, ids: list, error: BaseException):
        super().__init__(f"TP не встал: {error}")
        self.ids, self.error = ids, error


def ccxt_symbol(raw: str) -> str:
    """«BTCUSDT» → «BTC/USDT:USDT»."""
    return f"{raw[:-4]}/USDT:USDT"


def _market_info(m: dict) -> MarketInfo:
    step = m.get("precision", {}).get("amount") or 0.0001
    lim = m.get("limits", {})
    min_amt = (lim.get("amount") or {}).get("min") or step
    max_lev = (lim.get("leverage") or {}).get("max") or 125
    return MarketInfo(m["symbol"], float(step), float(min_amt), int(max_lev))


class PaperAdapter:
    """Позиции в памяти. Цены — через price_fn (в проде публичный тикер BingX)."""

    name = "paper"

    def __init__(self, markets: Optional[dict] = None, price_fn: Optional[Callable] = None, equity: float = 200.0,
                 hedged: bool = False):
        self.markets = markets or {}
        self._price_fn = price_fn
        self.equity = equity
        self.hedged = hedged
        self.positions: dict = {}      # one-way: ccxt symbol -> (side, amount)
        self.hpos: dict = {}           # hedge: (ccxt symbol, side) -> amount
        self.stops: dict = {}          # ccxt symbol -> {"tp":..,"sl":..,"amount":..}
        self.stop_ids: dict = {}       # ccxt symbol -> id текущих стопов (снимаются, как на бирже, только по id)
        self._sid = 0
        self.orders: list = []
        self._public = None

    async def load(self) -> None:
        if self.markets:
            return
        import ccxt.async_support as ccxt
        self._public = ccxt.bingx({"options": {"defaultType": "swap"}})
        mk = await self._public.load_markets()
        self.markets = {s: _market_info(m) for s, m in mk.items() if m.get("swap") and m.get("linear")}

    async def close(self) -> None:
        if self._public:
            await self._public.close()

    def market(self, raw: str) -> Optional[MarketInfo]:
        return self.markets.get(ccxt_symbol(raw))

    async def price(self, sym: str) -> float:
        if self._price_fn:
            return self._price_fn(sym)
        t = await self._public.fetch_ticker(sym)
        return float(t["last"])

    async def position(self, sym: str, side: Optional[str] = None):
        if self.hedged:
            sides = [side] if side else ["long", "short"]
            for s in sides:
                amt = self.hpos.get((sym, s), 0.0)
                if amt > 1e-12:
                    return s, amt
            return None, 0.0
        return self.positions.get(sym, (None, 0.0))

    async def open_positions(self, sym: str) -> list:
        """Все открытые позиции по монете: [{side, amount, entry, pnl}] (у бумажного входа и PnL нет)."""
        if self.hedged:
            return [{"side": s, "amount": a, "entry": None, "pnl": None, "leverage": None}
                    for (ps, s), a in self.hpos.items() if ps == sym and a > 1e-12]
        side, amt = self.positions.get(sym, (None, 0.0))
        return [{"side": side, "amount": amt, "entry": None, "pnl": None, "leverage": None}] if amt > 1e-12 else []

    async def balance(self):
        used = 0.0
        return self.equity, self.equity - used

    async def account(self) -> dict:
        return {"wallet": self.equity, "equity": self.equity, "free": self.equity}

    async def limit_order(self, sym: str, side: str, amount: float, price: float, pos_side: str) -> str:
        """Бумажная лимитка: исполняется целиком, когда цена дошла (проверка — в order_status)."""
        self._sid += 1
        oid = f"{sym}:lim:{self._sid}"
        self.limits = getattr(self, "limits", {})
        self.limits[oid] = {"sym": sym, "side": side, "amount": amount, "price": price, "pos_side": pos_side,
                            "status": "open", "filled": 0.0}
        self.orders.append(("limit", sym, side, amount, price))
        return oid

    async def order_status(self, sym: str, oid: str):
        o = getattr(self, "limits", {}).get(oid)
        if o is None:
            return "canceled", 0.0, None
        if o["status"] == "open":
            px = await self.price(sym)
            if (o["side"] == "buy" and px <= o["price"]) or (o["side"] == "sell" and px >= o["price"]):
                await self.market_order(sym, o["side"], o["amount"], False, o["pos_side"])
                o["status"], o["filled"] = "closed", o["amount"]
        return o["status"], o["filled"], o["price"] if o["filled"] else None

    async def margin_info(self, sym: str, side: str) -> Optional[dict]:
        """Бумажный счёт маржу и ликвидацию не моделирует."""
        return None

    async def add_margin(self, sym: str, side: str, amount: float) -> None:
        self.orders.append(("add_margin", sym, side, amount))

    async def prepare(self, sym: str, leverage: int, side: Optional[str] = None) -> None:
        self.orders.append(("prepare", sym, leverage))

    async def market_order(self, sym: str, side: str, amount: float, reduce_only: bool,
                           pos_side: Optional[str] = None, ref_px: Optional[float] = None) -> float:
        px = await self.price(sym)
        if self.hedged:
            ps = pos_side or ("long" if side == "buy" else "short")
            if reduce_only:
                ps = pos_side or ("short" if side == "buy" else "long")
                left = round(self.hpos.get((sym, ps), 0.0) - amount, 10)
                if left > 1e-12:
                    self.hpos[(sym, ps)] = left
                else:
                    self.hpos.pop((sym, ps), None)
            else:
                self.hpos[(sym, ps)] = round(self.hpos.get((sym, ps), 0.0) + amount, 10)
            self.orders.append(("market", sym, side, amount, reduce_only))
            return px
        cur_side, cur = self.positions.get(sym, (None, 0.0))
        pos_side = "long" if side == "buy" else "short"
        if reduce_only:
            left = round(cur - amount, 10)
            self.positions[sym] = (cur_side, left) if left > 1e-12 else (None, 0.0)
        else:
            self.positions[sym] = (pos_side, round(cur + amount, 10))
        self.orders.append(("market", sym, side, amount, reduce_only))
        return px

    async def set_stops(self, sym: str, pos_side: str, amount: float, tp, sl) -> list:
        self._sid += 1
        ids = [f"{sym}:tp:{self._sid}", f"{sym}:sl:{self._sid}"]
        self.stops[sym] = {"tp": tp, "sl": sl, "amount": amount}
        self.stop_ids[sym] = ids
        self.orders.append(("stops", sym, tp, sl, amount))
        return ids

    async def replace_stops(self, sym: str, pos_side: str, amount: float, tp, sl, old_ids: list,
                            old_tp: Optional[float] = None) -> list:
        await self.cancel_stops(sym, old_ids)
        return await self.set_stops(sym, pos_side, amount, tp, sl) if (tp or sl) else []

    async def cancel_stops(self, sym: str, ids: list) -> None:
        for oid in ids or []:
            lim = getattr(self, "limits", {}).get(oid)
            if lim and lim["status"] == "open":
                lim["status"] = "canceled"
        if set(ids or []) & set(self.stop_ids.get(sym, [])):
            self.stops.pop(sym, None)
            self.stop_ids.pop(sym, None)


class CcxtAdapter:
    """BingX USDT-M perpetual. sandbox=True — демо-счёт VST."""

    def __init__(self, api_key: str, secret: str, sandbox: bool):
        import ccxt.async_support as ccxt
        self.name = "demo" if sandbox else "live"
        self.currency = "VST" if sandbox else "USDT"      # демо-счёт BingX считается в виртуальных VST
        self.ex = ccxt.bingx({"apiKey": api_key, "secret": secret, "enableRateLimit": True,
                              "options": {"defaultType": "swap"}})
        if sandbox:
            self.ex.set_sandbox_mode(True)
        self.markets: dict = {}
        self.hedged = False

    async def load(self) -> None:
        mk = await self.ex.load_markets()
        self.markets = {s: _market_info(m) for s, m in mk.items() if m.get("swap") and m.get("linear")}
        # режим позиций (hedge/one-way) — настройка всего счёта Никиты; не меняем, только подстраиваемся
        try:
            mode = await self.ex.fetch_position_mode()
            self.hedged = bool(mode.get("hedged"))
        except Exception as e:
            log.warning("режим позиций не определён, считаю one-way: %s", e)

    async def close(self) -> None:
        await self.ex.close()

    def market(self, raw: str) -> Optional[MarketInfo]:
        return self.markets.get(ccxt_symbol(raw))

    async def price(self, sym: str) -> float:
        t = await self.ex.fetch_ticker(sym)
        return float(t["last"])

    async def position(self, sym: str, side: Optional[str] = None):
        """(сторона, объём в монетах). В hedge-режиме — позиция именно этой стороны."""
        found = []
        for p in await self.ex.fetch_positions([sym]):
            amt = float(p.get("contracts") or 0) * float(p.get("contractSize") or 1)
            if amt > 0:
                found.append((p.get("side"), amt))
        if side:
            for f in found:
                if f[0] == side:
                    return f
            if self.hedged:
                return None, 0.0
        return found[0] if found else (None, 0.0)

    async def open_positions(self, sym: str) -> list:
        out = []
        for p in await self.ex.fetch_positions([sym]):
            amt = float(p.get("contracts") or 0) * float(p.get("contractSize") or 1)
            if amt > 0:
                entry, pnl, lev = p.get("entryPrice"), p.get("unrealizedPnl"), p.get("leverage")
                out.append({"side": p.get("side"), "amount": amt, "entry": float(entry) if entry else None,
                            "pnl": float(pnl) if pnl is not None else None,
                            "leverage": float(lev) if lev else None})
        return out

    async def account(self) -> dict:
        """Счёт BingX: wallet — баланс без плавающего PnL, equity — с ним, free — доступно под новую маржу.
        ccxt «total» здесь не годится: это free + used, т.е. без плавающей прибыли, но за вычетом плавающих
        убытков (04.12: 288 при equity 358.7) — пропорция копий зависела от ручных позиций Никиты."""
        r = await self.ex.swapV2PrivateGetUserBalance()
        b = (r.get("data") or {}).get("balance") or {}
        f = lambda k: float(b.get(k) or 0)
        return {"wallet": f("balance"), "equity": f("equity"), "free": f("availableMargin")}

    async def balance(self):
        """(баланс без плавающего PnL, доступно)."""
        a = await self.account()
        return a["wallet"], a["free"]

    async def margin_info(self, sym: str, side: str) -> Optional[dict]:
        """Позиция этой стороны: {qty, entry, margin (текущая, с доливами), liq, isolated, lev} или None.
        ccxt ликвидацию BingX не разбирает — берём из сырого ответа."""
        for p in await self.ex.fetch_positions([sym]):
            i = p.get("info") or {}
            amt = abs(float(i.get("positionAmt") or 0))
            ps = (i.get("positionSide") or "").lower()
            pside = ps if ps in ("long", "short") else p.get("side")
            if amt <= 0 or (side and pside != side):
                continue
            num = lambda k: float(i[k]) if i.get(k) not in (None, "") and float(i[k]) != 0 else None
            return {"qty": amt, "entry": num("avgPrice"), "margin": num("margin"), "liq": num("liquidationPrice"),
                    "isolated": i.get("isolated") in (True, "true", "True"), "lev": num("leverage")}
        return None

    async def add_margin(self, sym: str, side: str, amount: float) -> None:
        """Долить изолированную маржу позиции (демо 04.12: +5 USDT сдвинули ликвидацию шорта 0.03756 → 0.04005)."""
        await self.ex.add_margin(sym, round(amount, 2), {"positionSide": side.upper() if self.hedged else "BOTH"})

    def _p(self, extra: dict) -> dict:
        return {**extra, "hedged": True} if self.hedged else extra

    async def limit_order(self, sym: str, side: str, amount: float, price: float, pos_side: str) -> str:
        """Лимитка на вход (поздний вход по цене Раста). → id ордера."""
        o = await self.ex.create_order(sym, "limit", side, amount, price, self._p({}))
        return o["id"]

    async def order_status(self, sym: str, oid: str):
        """(статус ccxt: open/closed/canceled, исполнено в монетах, средняя цена)."""
        o = await self.ex.fetch_order(oid, sym)
        return o.get("status"), float(o.get("filled") or 0), (float(o["average"]) if o.get("average") else None)

    async def move_own_sl(self, sym: str, side: str, sl: float) -> dict:
        """Своя (ручная) позиция Никиты: новый стоп-маркет на весь объём, затем снять прежние стопы ЭТОЙ стороны.
        Тейки (TAKE_PROFIT*, лимитки) не трогаем. Только по правилу, которое Никита поставил сам (/my_sl)."""
        mi = await self.margin_info(sym, side)
        if not mi or not mi.get("qty"):
            raise RuntimeError("позиции нет")
        ps = side.upper() if self.hedged else "BOTH"
        olds = []
        for o in await self.ex.fetch_open_orders(sym):
            i = o.get("info") or {}
            if i.get("type") in ("STOP_MARKET", "STOP") and (not self.hedged or (i.get("positionSide") or "") == ps):
                olds.append((o["id"], float(i.get("stopPrice") or 0) or None))
        close_side = "sell" if side == "long" else "buy"
        o = await self.ex.create_order(sym, "market", close_side, mi["qty"], None,
                                       self._p({"stopLossPrice": sl, "reduceOnly": True,
                                                "workingType": "CONTRACT_PRICE"}))
        for oid, _ in olds:
            await self.ex.cancel_order(oid, sym)
        return {"new": o["id"], "old_stops": [p for _, p in olds if p]}

    async def prepare(self, sym: str, leverage: int, side: Optional[str] = None) -> None:
        """Изолированная маржа и плечо. В hedge — только для стороны копии: другую сторону может держать сам Никита."""
        try:
            await self.ex.set_margin_mode("isolated", sym)
        except Exception as e:   # уже isolated / есть позиция
            log.info("margin mode %s: %s", sym, e)
        if not self.hedged:
            sides = ["BOTH"]
        else:
            sides = [side.upper()] if side else ["LONG", "SHORT"]
        for s in sides:
            await self.ex.set_leverage(leverage, sym, {"side": s})

    async def market_order(self, sym: str, side: str, amount: float, reduce_only: bool,
                           pos_side: Optional[str] = None, ref_px: Optional[float] = None) -> float:
        """Цена исполнения; биржа её в ответе часто не пишет — тогда ref_px (уже известная цена), без лишнего запроса."""
        params = self._p({"reduceOnly": True} if reduce_only else {})
        o = await self.ex.create_order(sym, "market", side, amount, None, params)
        return float(o.get("average") or o.get("price") or 0) or ref_px or await self.price(sym)

    async def set_stops(self, sym: str, pos_side: str, amount: float, tp, sl) -> list:
        return await self.replace_stops(sym, pos_side, amount, tp, sl, [])

    async def replace_stops(self, sym: str, pos_side: str, amount: float, tp, sl, old_ids: list,
                            old_tp: Optional[float] = None) -> list:
        """SL — стоп-маркет (сработает при любом движении), TP — лимитный ордер в стакане: мейкер 0.02% вместо
        тейкера 0.05% и ровно по цене тейка.
        Порядок: новый SL → снять старые (old_ids) → новый TP. Демо BingX 03.12 (hedge): вторую тейк-лимитку на
        весь объём при живой первой биржа не берёт («Insufficient available amount to close»), второй стоп берёт;
        лимитка по уже пройденной цене исполняется сразу и закрывает позицию — стоп после неё не встанет.
        Не встал новый SL — ошибка, старые стоят как стояли. Не встал TP — PartialStops, SL стоит.
        Позицию сократили — биржа сама уменьшает объём стопа (id тот же), а тейк-лимитку пересоздаёт под НОВЫМ id:
        по старому id её не снять, и новый TP упирается в неё. Тогда ищем свою лимитку по цене прежнего тейка
        (old_tp) на той же стороне позиции, снимаем и ставим TP ещё раз. Без old_tp чужие лимитки не трогаем.
        Позиция закрылась (тейком, стопом, руками) — биржа сама снимает оставшиеся ордера."""
        close_side = "sell" if pos_side == "long" else "buy"
        ids = []
        if sl:
            # по последней цене сделки, как у Раста («Trigger Price (Latest)») и у ручных стопов в приложении;
            # по умолчанию API ставит MARK_PRICE — 03.12 на всплеске последняя дошла до 54 654, маркировочная до
            # SL 54 650 — нет, и стоп бота не сработал
            o = await self.ex.create_order(sym, "market", close_side, amount, None,
                                           self._p({"stopLossPrice": sl, "reduceOnly": True,
                                                    "workingType": "CONTRACT_PRICE"}))
            ids.append(o["id"])
        await self.cancel_stops(sym, old_ids)
        if tp:
            try:
                try:
                    o = await self.ex.create_order(sym, "limit", close_side, amount, tp, self._p({"reduceOnly": True}))
                except Exception as e:
                    if not (old_tp and _close_blocked(e) and await self._cancel_stale_tp(sym, pos_side, close_side,
                                                                                         {old_tp, tp})):
                        raise
                    o = await self.ex.create_order(sym, "limit", close_side, amount, tp, self._p({"reduceOnly": True}))
                ids.append(o["id"])
            except Exception as e:
                if not ids:
                    raise
                raise PartialStops(ids, e)
        return ids

    async def _cancel_stale_tp(self, sym: str, pos_side: str, close_side: str, prices: set) -> bool:
        """Своя тейк-лимитка, пересозданная биржей под новым id: LIMIT на закрытие этой стороны по цене тейка."""
        found = False
        for o in await self.ex.fetch_open_orders(sym):
            info = o.get("info") or {}
            ps = (info.get("positionSide") or "").upper()
            if (info.get("type") == "LIMIT" and o.get("side") == close_side
                    and (not self.hedged or ps == pos_side.upper())
                    and any(o.get("price") is not None and abs(float(o["price"]) - p) < 1e-6 for p in prices)):
                await self.ex.cancel_order(o["id"], sym)
                log.info("сняла пересозданную биржей тейк-лимитку %s по %s", o["id"], o.get("price"))
                found = True
        return found

    async def cancel_stops(self, sym: str, ids: list) -> None:
        for oid in ids:
            try:
                await self.ex.cancel_order(oid, sym)
            except Exception as e:
                log.info("cancel %s: %s", oid, e)
