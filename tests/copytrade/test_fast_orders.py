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
    """ccxt-биржа: create_order с задержкой; SL можно заставить упасть."""

    def __init__(self, fail_sl=False):
        self.fail_sl = fail_sl
        self.created, self.cancelled = [], []
        self.n = 0

    async def create_order(self, sym, typ, side, amount, price, params):
        await asyncio.sleep(0.05)
        if self.fail_sl and "stopLossPrice" in params:
            raise RuntimeError("SL отклонён")
        self.n += 1
        self.created.append(params)
        return {"id": f"o{self.n}"}

    async def cancel_order(self, oid, sym):
        self.cancelled.append(oid)


def ccxt_adapter(ex):
    ad = CcxtAdapter.__new__(CcxtAdapter)
    ad.ex, ad.hedged, ad.markets, ad.name = ex, True, {}, "live"
    return ad


def test_tp_and_sl_go_out_together():
    ex = FakeEx()
    ad = ccxt_adapter(ex)

    async def go():
        t = asyncio.get_running_loop().time()
        ids = await ad.set_stops(BTC, "short", 0.05, 51501.0, 52211.0)
        return ids, asyncio.get_running_loop().time() - t
    ids, took = asyncio.run(go())
    assert sorted(ids) == ["o1", "o2"] and took < 0.09          # параллельно: одно ожидание, а не два


def test_failed_sl_cancels_the_tp_that_went_through():
    """Не оставлять на бирже одинокий TP без учёта: ошибка — значит стопов нет, и об этом скажет сторож."""
    ex = FakeEx(fail_sl=True)
    ad = ccxt_adapter(ex)
    with pytest.raises(RuntimeError):
        asyncio.run(ad.set_stops(BTC, "short", 0.05, 51501.0, 52211.0))
    assert ex.cancelled == ["o1"]
