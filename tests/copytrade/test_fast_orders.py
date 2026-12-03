"""Путь до биржи при скальпе: меньше последовательных запросов к BingX (каждый ~0.3–0.4 с)."""
import asyncio

import pytest

from copytrade.copier import Copier
from copytrade.exchange import CcxtAdapter, MarketInfo, PaperAdapter
from copytrade.model import Event, Pos

BTC = "BTC/USDT:USDT"


class Recorder(PaperAdapter):
    """Бумажный адаптер, который пишет порядок вызовов."""

    def __init__(self, **kw):
        super().__init__(markets={BTC: MarketInfo(BTC, 0.0001, 0.0001, 125)}, price_fn=lambda s: 52000.0,
                         equity=300.0, hedged=True, **kw)
        self.calls = []

    async def position(self, sym, side=None):
        self.calls.append("position")
        return await super().position(sym, side)

    async def price(self, sym):
        if not getattr(self, "_filling", False):        # цена внутри бумажного исполнения — не запрос копировщика
            self.calls.append("price")
        return await super().price(sym)

    async def balance(self):
        self.calls.append("balance")
        return await super().balance()

    async def prepare(self, sym, leverage, side=None):
        self.calls.append(f"prepare:{side}")
        return await super().prepare(sym, leverage, side)

    async def market_order(self, *a, **kw):
        self.calls.append("market")
        self._filling = True
        try:
            return await super().market_order(*a, **kw)
        finally:
            self._filling = False

    async def set_stops(self, *a, **kw):
        self.calls.append("stops")
        return await super().set_stops(*a, **kw)


def his(size=0.1, tp=51501.0, sl=52211.0):
    return Pos("BTCUSDT", "short", size, 52036.3, 86.7, 52047.9, tp, sl, True)


def test_open_goes_straight_to_stops_and_sets_leverage_for_its_side_only():
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    assert ad.calls[-3:] == ["prepare:short", "market", "stops"]       # после входа — сразу стопы, без сверки
    assert ad.calls.count("position") == 1
    assert ad.stops[BTC]["sl"] == 52211.0


def test_leverage_is_not_set_again_for_the_next_trade():
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    asyncio.run(c.on_event(Event("close", "BTCUSDT", his(), None, side="short"), None))
    ad.calls.clear()
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    assert not any(x.startswith("prepare") for x in ad.calls)


class FakeEx:
    """ccxt-биржа: create_order с задержкой; SL или TP можно заставить упасть."""

    def __init__(self, fail_sl=False, fail_tp=False):
        self.fail_sl, self.fail_tp = fail_sl, fail_tp
        self.created, self.cancelled = [], []
        self.n = 0

    async def create_order(self, sym, typ, side, amount, price, params):
        await asyncio.sleep(0.01)
        if self.fail_sl and "stopLossPrice" in params:
            raise RuntimeError("SL отклонён")
        if self.fail_tp and typ == "limit":
            raise RuntimeError("position not exist")
        self.n += 1
        self.created.append((typ, side, amount, price, params))
        return {"id": f"o{self.n}"}

    async def cancel_order(self, oid, sym):
        self.cancelled.append(oid)


def ccxt_adapter(ex):
    ad = CcxtAdapter.__new__(CcxtAdapter)
    ad.ex, ad.hedged, ad.markets, ad.name = ex, True, {}, "live"
    return ad


def test_sl_first_then_tp_as_resting_limit():
    """TP — лимитный ордер в стакане (мейкер 0.02% вместо 0.05% и без проскальзывания), SL — стоп-маркет.
    Сначала SL: лимитка по уже пройденной цене исполняется сразу и закрывает позицию — стоп после неё не встанет
    (демо BingX 03.12: «position not exist»)."""
    ex = FakeEx()
    ids = asyncio.run(ccxt_adapter(ex).set_stops(BTC, "short", 0.05, 51501.0, 52211.0))
    assert ids == ["o1", "o2"]
    (t1, s1, a1, p1, k1), (t2, s2, a2, p2, k2) = ex.created
    assert (t1, s1, a1, p1, k1["stopLossPrice"]) == ("market", "buy", 0.05, None, 52211.0)
    assert k1["workingType"] == "CONTRACT_PRICE"           # по последней цене, как стопы Раста и ручные
    assert (t2, s2, a2, p2) == ("limit", "buy", 0.05, 51501.0)
    assert k2.get("reduceOnly") and k2.get("hedged") and "takeProfitPrice" not in k2


def test_failed_sl_places_nothing():
    ex = FakeEx(fail_sl=True)
    with pytest.raises(RuntimeError):
        asyncio.run(ccxt_adapter(ex).set_stops(BTC, "short", 0.05, 51501.0, 52211.0))
    assert ex.created == []


def test_failed_tp_keeps_sl():
    """TP не встал — SL остаётся на бирже (его снимать нельзя), копировщик узнаёт об этом."""
    from copytrade.exchange import PartialStops
    ex = FakeEx(fail_tp=True)
    with pytest.raises(PartialStops) as e:
        asyncio.run(ccxt_adapter(ex).set_stops(BTC, "short", 0.05, 51501.0, 52211.0))
    assert e.value.ids == ["o1"] and ex.cancelled == []


def test_copier_reports_sl_kept_when_tp_failed():
    from copytrade.exchange import PartialStops

    class TPFails(Recorder):
        async def set_stops(self, sym, pos_side, amount, tp, sl):
            raise PartialStops(["sl1"], RuntimeError("position not exist"))
    ad = TPFails()
    c = Copier(ad, max_leverage=125)
    msgs = asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    st = c.syms[("BTCUSDT", "short")]
    assert st.stop_ids == ["sl1"] and st.sl == 52211.0 and st.tp is None
    assert any("SL 52 211 стоит" in m.text and "TP" in m.text for m in msgs), [m.text for m in msgs]


def test_replace_stops_new_sl_then_old_removed_then_new_tp():
    """Демо BingX 03.12: вторую тейк-лимитку на весь объём, пока стоит первая, биржа не берёт («Insufficient
    available amount to close»), второй стоп — берёт. Перестановка: новый SL → снять старые → новый TP.
    Позиция ни на миг не без стопа."""
    ex = FakeEx()
    log = []
    orig_create, orig_cancel = ex.create_order, ex.cancel_order

    async def create(*a):
        r = await orig_create(*a)
        log.append(("create", a[1], r["id"]))
        return r

    async def cancel(oid, sym):
        log.append(("cancel", oid))
        await orig_cancel(oid, sym)
    ex.create_order, ex.cancel_order = create, cancel
    ids = asyncio.run(ccxt_adapter(ex).replace_stops(BTC, "long", 0.05, 54000.0, 51000.0, ["old_sl", "old_tp"]))
    assert log == [("create", "market", "o1"), ("cancel", "old_sl"), ("cancel", "old_tp"), ("create", "limit", "o2")]
    assert ids == ["o1", "o2"]


def test_replace_stops_keeps_old_when_new_sl_fails():
    ex = FakeEx(fail_sl=True)
    with pytest.raises(RuntimeError):
        asyncio.run(ccxt_adapter(ex).replace_stops(BTC, "long", 0.05, 54000.0, 51000.0, ["old_sl", "old_tp"]))
    assert ex.cancelled == []                                   # старые стопы остаются стоять


def test_rast_moves_stops_copy_follows_with_replace():
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    old = list(c.syms[("BTCUSDT", "short")].stop_ids)
    moved = his(tp=51800.0, sl=52036.3)
    asyncio.run(c.on_event(Event("tpsl", "BTCUSDT", his(), moved, side="short"), 0.5, auto=True))
    st = c.syms[("BTCUSDT", "short")]
    assert (st.tp, st.sl) == (51800.0, 52036.3) and st.stop_ids and st.stop_ids != old
    assert ad.stops[BTC]["sl"] == 52036.3


class ResizingEx(FakeEx):
    """Как BingX после сокращения позиции: наша тейк-лимитка пересоздана под новым id; пока она стоит, вторая
    лимитка на весь объём отклоняется (101212)."""

    def __init__(self):
        super().__init__()
        self.resting = {"id": "resized_tp", "price": 52228.1, "side": "buy", "info": {"type": "LIMIT", "positionSide": "SHORT"}}
        self.fetched = 0

    async def create_order(self, sym, typ, side, amount, price, params):
        if typ == "limit" and self.resting is not None:
            raise RuntimeError('bingx {"code":101212,"msg":"Insufficient available amount to close"}')
        return await super().create_order(sym, typ, side, amount, price, params)

    async def fetch_open_orders(self, sym):
        self.fetched += 1
        others = [{"id": "his_own", "price": 50000.0, "side": "buy", "info": {"type": "LIMIT", "positionSide": "SHORT"}}]
        return others + ([self.resting] if self.resting else [])

    async def cancel_order(self, oid, sym):
        await super().cancel_order(oid, sym)
        if self.resting and oid == self.resting["id"]:
            self.resting = None


def test_stale_tp_after_reduce_is_found_by_price_and_replaced():
    ex = ResizingEx()
    ad = ccxt_adapter(ex)
    ids = asyncio.run(ad.replace_stops(BTC, "short", 0.001, 52228.1, 53341.6, ["old_sl", "old_tp_gone"], old_tp=52228.1))
    assert "resized_tp" in ex.cancelled and "his_own" not in ex.cancelled      # чужую лимитку не трогаем
    assert len(ids) == 2 and ex.created[-1][0] == "limit"


def test_stale_tp_without_known_price_is_not_guessed():
    from copytrade.exchange import PartialStops
    ex = ResizingEx()
    with pytest.raises(PartialStops):
        asyncio.run(ccxt_adapter(ex).replace_stops(BTC, "short", 0.001, 52000.0, 53341.6, ["old_sl"], old_tp=None))
    assert "resized_tp" not in ex.cancelled


def test_copy_closed_by_hand_then_rast_closes_no_stale_offer():
    """03.12: Никита закрыл копию руками раньше Раста. Раст закрыл — бот предлагал «Закрыть твою копию?» и
    продолжал считать её своей: следующий LONG Раста он принял бы за «копия разошлась» и не скопировал."""
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    key = ("BTCUSDT", "short")
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    ad.hpos.pop((BTC, "short"))                                  # закрыл руками на бирже
    msgs = asyncio.run(c.on_event(Event("close", "BTCUSDT", his(), None, side="short"), None, auto=False))
    assert key not in c.syms and not any(m.buttons for m in msgs)
    assert any("уже закрыта" in m.text for m in msgs)


def test_stale_copy_does_not_block_next_open():
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    key = ("BTCUSDT", "short")
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(), side="short"), 0.5))
    ad.hpos.pop((BTC, "short"))                                  # закрылась на бирже, Раст ещё держал
    # бот пропустил его закрытие (не видел панель) — Раст открыл новую
    msgs = asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(size=0.2), side="short"), 0.5))
    assert c.managed(key) and c.syms[key].expected == 0.1 and ad.hpos[(BTC, "short")] == 0.1
    assert any("уже закрыта" in m.text for m in msgs)


def test_resync_puts_rasts_stops_on_managed_copy_in_auto():
    """03.12: SL Раста не читался — копия стояла без стопов; после перезапуска стопы прочитались, но сверка
    только писала «копия на месте». Теперь в автомате сверка сразу ставит его TP/SL на копию."""
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(tp=None, sl=None), side="short"), 0.5))
    assert not c.syms[("BTCUSDT", "short")].stop_ids
    msgs = asyncio.run(c.resync({("BTCUSDT", "short"): his()}, 0.5, "Сверка:", auto=True))
    st = c.syms[("BTCUSDT", "short")]
    assert (st.tp, st.sl) == (51501.0, 52211.0) and st.stop_ids
    assert any("TP/SL" in m.text for m in msgs)


def test_resync_offers_rasts_stops_in_confirm_mode():
    ad = Recorder()
    c = Copier(ad, max_leverage=125)
    asyncio.run(c.on_event(Event("open", "BTCUSDT", None, his(tp=None, sl=None), side="short"), 0.5))
    msgs = asyncio.run(c.resync({("BTCUSDT", "short"): his()}, 0.5, "Сверка:"))
    assert not c.syms[("BTCUSDT", "short")].stop_ids
    assert any(m.buttons and "52 211" in m.text for m in msgs)
