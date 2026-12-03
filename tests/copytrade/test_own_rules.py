"""/my_sl: правило Никиты для своей позиции — «цена дошла до X → мой SL на Y, тейк не трогать» (04.12, STRK)."""
import asyncio

import pytest

from copytrade import shared
from copytrade.exchange import CcxtAdapter, MarketInfo
from copytrade.own_rules import OwnRules

STRK = "STRK/USDT:USDT"


class Ex:
    def __init__(self, price=0.0364, qty=39154.267, side="short"):
        self.px = price
        self.pos = {side: {"qty": qty, "entry": 0.03828}} if qty else {}
        self.moves = []

    def market(self, raw):
        return MarketInfo(STRK, 1.0, 1.0, 50) if raw == "STRKUSDT" else None

    async def price(self, sym):
        return self.px

    async def margin_info(self, sym, side):
        return self.pos.get(side)

    async def move_own_sl(self, sym, side, sl):
        self.moves.append((sym, side, sl))
        return {"new": "n1", "old_stops": [0.03685]}


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "DATA_DIR", str(tmp_path))


def run(c):
    return asyncio.run(c)


def test_rule_waits_then_moves_stop_once():
    ex = Ex()
    r = OwnRules(ex)
    msgs = run(r.add("STRK", 0.0361, 0.035))
    assert "SHORT STRKUSDT" in msgs[0] and "≤ 0.035" in msgs[0] and "0.0361" in msgs[0] and not ex.moves
    assert run(r.check()) == []
    ex.px = 0.0349
    msgs = run(r.check())
    assert ex.moves == [(STRK, "short", 0.0361)]
    assert "переставил SL твоего SHORT" in msgs[0] and "был 0.03685" in msgs[0] and "Тейк не трогал" in msgs[0]
    assert r.rules == [] and run(r.check()) == []          # один раз
    assert OwnRules(ex).rules == []                        # и после перезапуска правила нет


def test_rule_survives_restart_and_fires_immediately_if_already_there():
    ex = Ex()
    run(OwnRules(ex).add("STRKUSDT", 0.0361, 0.035))
    r2 = OwnRules(ex)
    assert len(r2.rules) == 1 and "цена ≤ 0.035 → SL 0.0361" in r2.describe()
    ex2 = Ex(price=0.0348)
    msgs = run(OwnRules(ex2).add("STRK", 0.0361, 0.035))
    assert ex2.moves and any("переставил" in m for m in msgs)


def test_rule_refuses_nonsense_and_foreign_positions():
    assert "выше" in run(OwnRules(Ex()).add("STRK", 0.034, 0.035))[0]           # SL шорта ниже уровня
    assert "нет" in run(OwnRules(Ex(qty=0)).add("STRK", 0.0361, 0.035))[0]
    assert "копия бота" in run(OwnRules(Ex(), is_managed=lambda k: True).add("STRK", 0.0361, 0.035))[0]
    assert "нет на BingX" in run(OwnRules(Ex()).add("ZZZ", 1, 2))[0]


def test_position_closed_before_trigger_drops_rule():
    ex = Ex()
    r = OwnRules(ex)
    run(r.add("STRK", 0.0361, 0.035))
    ex.pos = {}
    ex.px = 0.0349
    assert "уже нет" in run(r.check())[0] and r.rules == [] and not ex.moves


def test_off_removes_rules():
    r = OwnRules(Ex())
    run(r.add("STRK", 0.0361, 0.035))
    assert r.remove("STRK") == ["Снял правил: 1."] and r.rules == []


class FakeCcxt:
    """Открытые ордера как на живом счёте 04.12: SL и TP «на всю позицию» из приложения + чужая сторона."""

    def __init__(self):
        self.created, self.cancelled = [], []

    async def fetch_positions(self, syms):
        return [{"info": {"positionSide": "SHORT", "positionAmt": "39154.267", "avgPrice": "0.03828",
                          "margin": "169.7", "liquidationPrice": "0.03998", "isolated": True, "leverage": "20"}}]

    async def fetch_open_orders(self, sym):
        return [{"id": "sl1", "info": {"type": "STOP_MARKET", "positionSide": "SHORT", "stopPrice": "0.03685"}},
                {"id": "tp1", "info": {"type": "TAKE_PROFIT_MARKET", "positionSide": "SHORT", "stopPrice": "0.03342"}},
                {"id": "sl_long", "info": {"type": "STOP_MARKET", "positionSide": "LONG", "stopPrice": "0.03"}}]

    async def create_order(self, sym, typ, side, amount, price, params):
        self.created.append((typ, side, amount, params))
        return {"id": "new"}

    async def cancel_order(self, oid, sym):
        self.cancelled.append(oid)


def test_adapter_moves_only_stop_of_that_side_and_keeps_take_profit():
    ad = CcxtAdapter.__new__(CcxtAdapter)
    ad.ex, ad.hedged, ad.markets, ad.name = FakeCcxt(), True, {}, "live"
    res = run(ad.move_own_sl(STRK, "short", 0.0361))
    (typ, side, amount, params), = ad.ex.created
    assert (typ, side, amount) == ("market", "buy", 39154.267)
    assert params["stopLossPrice"] == 0.0361 and params["workingType"] == "CONTRACT_PRICE" and params["reduceOnly"]
    assert ad.ex.cancelled == ["sl1"]                          # тейк и стоп другой стороны не тронуты
    assert res == {"new": "new", "old_stops": [0.03685]}
