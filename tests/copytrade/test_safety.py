"""Безопасность ночного автомата (04.12): ликвидация копии против стопа, аварийный стоп, предохранитель, k.

Биржа — бумажная с моделью изолированной маржи: вход, маржа, ликвидация по той же формуле, что у BingX."""
import asyncio
import time

import pytest

from copytrade import margin as mg
from copytrade import shared
from copytrade.copier import EMERGENCY_AFTER, Copier
from copytrade.exchange import MarketInfo, PaperAdapter
from copytrade.model import Event, Pos, Reading

STRK, BTC = "STRK/USDT:USDT", "BTC/USDT:USDT"
M_RATE = 0.004


class MarginEx(PaperAdapter):
    """Изолированная маржа: на вход — номинал/плечо; ликвидация — формула BingX; долив — += к марже."""

    def __init__(self, price=0.03968, equity=400.0, free=None):
        super().__init__(markets={STRK: MarketInfo(STRK, 1.0, 1.0, 50), BTC: MarketInfo(BTC, 0.0001, 0.0001, 125)},
                         price_fn=lambda s: self.px[s], equity=equity, hedged=True)
        self.px = {STRK: price, BTC: 54000.0}
        self.name = "live"
        self.lev = {}
        self.pos = {}              # (sym, side) -> {qty, entry, margin}
        self.added = []
        self.free_override = free

    async def prepare(self, sym, leverage, side=None):
        self.lev[(sym, side)] = leverage
        await super().prepare(sym, leverage, side)

    async def market_order(self, sym, side, amount, reduce_only, pos_side=None, ref_px=None):
        px = await super().market_order(sym, side, amount, reduce_only, pos_side, ref_px)
        ps = pos_side or ("long" if side == "buy" else "short")
        p = self.pos.get((sym, ps))
        if reduce_only:
            if p:
                left = p["qty"] - amount
                if left <= 1e-12:
                    self.pos.pop((sym, ps))
                else:
                    p["margin"] *= left / p["qty"]
                    p["qty"] = left
        else:
            lev = self.lev.get((sym, ps), 10)
            if p:
                p["entry"] = (p["entry"] * p["qty"] + px * amount) / (p["qty"] + amount)
                p["qty"] += amount
                p["margin"] += amount * px / lev
            else:
                self.pos[(sym, ps)] = {"qty": amount, "entry": px, "margin": amount * px / lev}
        return px

    async def balance(self):
        used = sum(p["margin"] for p in self.pos.values())
        free = self.free_override if self.free_override is not None else self.equity - used
        return self.equity, free

    async def margin_info(self, sym, side):
        p = self.pos.get((sym, side))
        if not p:
            return None
        return {"qty": p["qty"], "entry": p["entry"], "margin": p["margin"],
                "liq": mg.liq_price(side, p["qty"], p["entry"], p["margin"], M_RATE), "isolated": True,
                "lev": self.lev.get((sym, side))}

    async def add_margin(self, sym, side, amount):
        self.added.append(round(amount, 2))
        self.pos[(sym, side)]["margin"] += amount


def strk(sl=None, tp=None, size=50000.0, avg=0.04002, known=True, lev_margin=101.34):
    return Pos("STRKUSDT", "short", size, avg, lev_margin, avg, tp, sl, known)


def run(c):
    return asyncio.run(c)


def texts(msgs):
    return " | ".join(m.text for m in msgs)


def liq_of(ad, key=(STRK, "short")):
    p = ad.pos[key]
    return mg.liq_price(key[1], p["qty"], p["entry"], p["margin"], M_RATE)


def test_open_with_stop_uses_leverage_that_keeps_liquidation_beyond_it():
    """22:47: Раст 20x со стопом 0.0417 у своей ликвидации; копия по 0.03968 — плечо от стопа, не 20x."""
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    msgs = run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    lev = ad.lev[(STRK, "short")]
    assert lev < 20 and lev == mg.lev_for_sl("short", 0.03968, 0.0417, 20)
    assert f"{lev}x — по стопу 0.0417, у Раста 20x" in texts(msgs)
    assert mg.liq_ok("short", ad.pos[(STRK, "short")]["entry"], liq_of(ad), 0.0417)
    assert ad.stops[STRK]["sl"] == 0.0417 and not ad.added            # маржи хватает сразу


def test_his_stop_moved_beyond_copy_liquidation_adds_margin():
    """Стоп сдвинули к 0.0425 — у копии на 20x (стопа при входе не было) ликвидация ~0.0415: бот доливает."""
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    run(c.on_event(Event("open", "STRKUSDT", None, strk(known=False), side="short"), 0.5))
    assert ad.lev[(STRK, "short")] == 20
    assert liq_of(ad) < 0.0425
    msgs = run(c.on_event(Event("tpsl", "STRKUSDT", strk(known=False), strk(sl=0.0425, tp=0.0333),
                                side="short"), 0.5))
    assert ad.added and ad.added[0] > 20
    assert mg.liq_ok("short", ad.pos[(STRK, "short")]["entry"], liq_of(ad), 0.0425)
    t = texts(msgs)
    assert "TP/SL SHORT STRKUSDT → TP 0.0333 / SL 0.0425" in t and "Долил $" in t and "ликвидация теперь" in t
    # повторная проверка ничего не доливает
    ad.added.clear()
    assert run(c.guard_all()) == [] and not ad.added


def test_not_enough_free_margin_warns_once_and_adds_what_it_can():
    ad = MarginEx(free=5.0)
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    run(c.on_event(Event("open", "STRKUSDT", None, strk(known=False), side="short"), 0.5))
    msgs = run(c.on_event(Event("tpsl", "STRKUSDT", strk(known=False), strk(sl=0.0425), side="short"), 0.5))
    assert ad.added == [4.75]
    assert "свободно было только на $4.75" in texts(msgs)
    ad.free_override = 0.0
    assert run(c.guard_all()) == []                                    # только что предупредил — не спамит
    c._guard_warned[("STRKUSDT", "short")] -= 601                      # прошло 10 мин
    assert "свободных средств нет" in texts(run(c.guard_all()))
    assert run(c.guard_all()) == []


def test_no_stop_for_two_minutes_gets_emergency_stop_and_his_stop_replaces_it():
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=None, known=True), side="short"), 0.5))
    key = ("STRKUSDT", "short")
    now = time.time()
    assert run(c.emergency_stops({key: strk(known=True)}, now, 400.0)) == []      # отсчёт пошёл
    msgs = run(c.emergency_stops({key: strk(known=True)}, now + EMERGENCY_AFTER + 1, 400.0))
    st = c.syms[key]
    p = ad.pos[(STRK, "short")]
    assert st.emergency and st.sl and ad.stops[STRK]["sl"] == st.sl
    assert (st.sl - p["entry"]) * p["qty"] <= 0.15 * 400 + 0.5            # ≤ 15% капитала
    assert st.sl < liq_of(ad)
    assert "аварийный SL" in texts(msgs)
    # Раст поставил только TP — аварийный SL остаётся
    run(c.on_event(Event("tpsl", "STRKUSDT", strk(known=True), strk(tp=0.035), side="short"), 0.5))
    assert c.syms[key].sl == st.sl and c.syms[key].emergency and ad.stops[STRK]["tp"] == 0.035
    # Раст поставил свой SL — встаёт его
    run(c.on_event(Event("tpsl", "STRKUSDT", strk(tp=0.035), strk(tp=0.035, sl=0.0415), side="short"), 0.5))
    assert c.syms[key].sl == 0.0415 and not c.syms[key].emergency
    assert run(c.emergency_stops({}, now + 10 * EMERGENCY_AFTER, 400.0)) == []


def test_breaker_blocks_new_copies_and_adds_but_keeps_managing():
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    c.blocked = "сработал предохранитель"
    key = ("STRKUSDT", "short")
    before = c.syms[key].expected
    msgs = run(c.on_event(Event("increase", "STRKUSDT", strk(sl=0.0417), strk(size=80000.0, sl=0.0417),
                                side="short"), 0.5))
    assert c.syms[key].expected == before and "не доливаю: сработал предохранитель" in texts(msgs)
    msgs = run(c.on_event(Event("open", "BTCUSDT", None,
                                Pos("BTCUSDT", "long", 0.1, 54000, 108, 54000, None, 53500, True), side="long"),
                          0.5))
    assert ("BTCUSDT", "long") not in c.syms and "не копирую: сработал предохранитель" in texts(msgs)
    # сокращение и закрытие — как обычно
    run(c.on_event(Event("decrease", "STRKUSDT", strk(size=80000.0, sl=0.0417), strk(size=40000.0, sl=0.0417),
                         side="short"), 0.5))
    assert c.syms[key].expected == pytest.approx(before / 2, abs=1)
    run(c.on_event(Event("close", "STRKUSDT", strk(size=40000.0), None, side="short"), None))
    assert key not in c.syms and (STRK, "short") not in ad.pos


def test_breaker_does_not_block_users_own_button():
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["BTCUSDT"])
    c.blocked = "сработал предохранитель"
    msgs = run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    oid = next(iter(c.offers))
    run(c.answer_offer(oid, True, {("STRKUSDT", "short"): strk(sl=0.0417)}, 0.5))
    assert ("STRKUSDT", "short") in c.syms


# ---------- App: предохранитель и k ----------
class FakeTG:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)

    def texts(self):
        return [getattr(m, "text", m) for m in self.sent]


class Acct(PaperAdapter):
    def __init__(self):
        super().__init__(markets={BTC: MarketInfo(BTC, 0.0001, 0.0001)}, price_fn=lambda s: 54000.0, hedged=True)
        self.a = {"wallet": 340.0, "equity": 400.0, "free": 300.0}

    async def account(self):
        return dict(self.a)

    async def balance(self):
        return self.a["wallet"], self.a["free"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "DATA_DIR", str(tmp_path))
    shared.save_settings(mode="live")
    from copytrade import main as m
    a = m.App(source=object(), reader=object(), notifier=FakeTG())
    a.adapter = Acct()
    a.copier = Copier(a.adapter)
    a.mode = "live"
    return a


def test_breaker_trips_at_25_percent_and_resets_when_auto_turned_on(app):
    shared.save_settings(auto=True)
    app.settings = shared.load_settings()
    asyncio.run(app.refresh_equity())
    assert app.risk["base"] == 400.0 and not app.copier.blocked
    app.adapter.a["equity"] = 310.0                         # −22.5% — ещё нет
    asyncio.run(app.refresh_equity())
    assert not app.copier.blocked
    app.adapter.a["equity"] = 299.0                         # −25.25%
    asyncio.run(app.refresh_equity())
    assert app.copier.blocked and "предохранитель" in app.copier.blocked
    assert any("⛔ Предохранитель" in t for t in app.tg.texts())
    n = len(app.tg.sent)
    asyncio.run(app.refresh_equity())
    assert len(app.tg.sent) == n                             # одно предупреждение
    # состояние переживает перезапуск
    from copytrade import main as m
    b = m.App(source=object(), reader=object(), notifier=FakeTG())
    assert b.risk.get("tripped")
    # выключил и включил автомат — новая точка отсчёта
    shared.save_settings(auto=False)
    asyncio.run(app.apply_settings())
    shared.save_settings(auto=True)
    asyncio.run(app.apply_settings())
    assert not app.copier.blocked and app.risk["base"] == 299.0 and not app.risk["tripped"]
    assert any("Предохранитель снят" in t for t in app.tg.texts())


def test_k_uses_wallet_and_his_balance_without_floating_pnl(app):
    """Его Assets Value 482.01 при шорте 50k по 0.04286 и mark 0.03959 (+163.5) → база 318.5;
    наш кошелёк 340 (без плавающего), а не equity 400."""
    shared.save_settings(mult=0.7)
    app.settings = shared.load_settings()
    asyncio.run(app.refresh_equity())
    r = Reading(True, (Pos("STRKUSDT", "short", 50000.0, 0.04286, 108.5257, 0.03959),), 1, 482.0077, "")
    assert app.his_base(r) == pytest.approx(482.0077 - 163.5)
    app.his_balance, app.last_balance = app.his_base(r), time.time()
    assert asyncio.run(app.k_now()) == pytest.approx(340.0 / (482.0077 - 163.5) * 0.7)


# ---------- поздний вход лимиткой по цене Раста ----------
def late():
    """Раст шортанул по 0.04002, а цена уже 0.03900 — на 2.5% хуже для копии."""
    ad = MarginEx(price=0.03900)
    return ad, Copier(ad, max_leverage=50, auto_symbols=["*"])


def test_late_entry_places_limit_at_his_price_and_sets_stops_when_filled():
    ad, c = late()
    key = ("STRKUSDT", "short")
    msgs = run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    assert "цена ушла" in texts(msgs) and "лимитку SHORT" in texts(msgs) and "по его цене 0.04002" in texts(msgs)
    assert key not in c.syms and key in c.pending and not ad.pos
    his = {key: strk(sl=0.0417, tp=0.0333)}
    assert run(c.poll_pending(his, 0.5)) == []                       # цена не дошла
    ad.px[STRK] = 0.04010                                            # вернулась к его входу
    msgs = run(c.poll_pending(his, 0.5))
    assert "Лимитка на вход исполнилась" in texts(msgs) and key in c.syms and key not in c.pending
    assert ad.pos[(STRK, "short")]["entry"] == pytest.approx(0.0401)
    assert ad.stops[STRK]["sl"] == 0.0417 and ad.stops[STRK]["tp"] == 0.0333
    assert mg.liq_ok("short", 0.0401, liq_of(ad), 0.0417)


def test_late_entry_cancelled_when_he_closes_first_or_time_runs_out():
    ad, c = late()
    key = ("STRKUSDT", "short")
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    oid = c.pending[key]["oid"]
    msgs = run(c.on_event(Event("close", "STRKUSDT", strk(sl=0.0417), None, side="short"), None))
    assert "до исполнения лимитки" in texts(msgs) and "копии нет" in texts(msgs)
    assert key not in c.pending and key not in c.syms and ad.limits[oid]["status"] == "canceled"
    # тайм-аут
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    c.pending[key]["until"] = time.time() - 1
    msgs = run(c.poll_pending({key: strk(sl=0.0417)}, 0.5))
    assert "не исполнилась за 15 мин" in texts(msgs) and key not in c.pending and not ad.pos


def test_late_entry_survives_restart_and_offer_does_not_double_it():
    ad, c = late()
    key = ("STRKUSDT", "short")
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    c2 = Copier(ad, max_leverage=50, auto_symbols=["*"])
    c2.restore(c.dump())
    assert key in c2.pending and c2.pending[key]["px"] == 0.04002
    msgs = run(c2._sync(key, strk(sl=0.0417), 0.5))
    assert "уже стоит лимитка" in texts(msgs) and len([o for o in ad.orders if o[0] == "limit"]) == 1
    # Раст переставил стопы, пока ждём, — молча; при исполнении встанут его текущие
    assert run(c2.on_event(Event("tpsl", "STRKUSDT", strk(sl=0.0417), strk(sl=0.0420), side="short"), 0.5)) == []
    ad.px[STRK] = 0.0401
    run(c2.poll_pending({key: strk(sl=0.0420)}, 0.5))
    assert ad.stops[STRK]["sl"] == 0.0420


def test_small_gap_enters_by_market():
    ad = MarginEx(price=0.03990)                                     # 0.3% хуже — по рынку
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    run(c.on_event(Event("open", "STRKUSDT", None, strk(sl=0.0417), side="short"), 0.5))
    assert ("STRKUSDT", "short") in c.syms and not c.pending


def test_coin_missing_on_bingx_is_reported_without_buttons():
    """03.12: BZ (нефть в TradFi BitBase) — бот предлагал «Открыть по рынку», а на BingX такой пары нет."""
    ad = MarginEx()
    c = Copier(ad, max_leverage=50, auto_symbols=["*"])
    bz = Pos("BZUSDT", "long", 50.0, 93.76, 163.8, 93.74, 110.0, 91.5, True)
    msgs = run(c.resync({("BZUSDT", "long"): bz}, 0.5, "Сверка:"))
    assert all(not m.buttons for m in msgs) and "BZUSDT на BingX нет" in texts(msgs)
    msgs = run(c.on_event(Event("tpsl", "BZUSDT", bz, bz, side="long"), 0.5))
    assert all(not m.buttons for m in msgs)
