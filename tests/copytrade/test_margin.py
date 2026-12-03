"""Ликвидация копии против стопа: плечо, долив маржи, аварийный стоп (числа — с демо BingX и вечера 03.12)."""
import pytest

from copytrade import margin as mg


def test_formula_matches_bingx_demo_add_margin():
    """Демо 04.12: шорт STRK 2000 по 0.03593, маржа 3.5339, ликвидация 0.03756; +5 USDT → 0.04005."""
    m = mg.mmr_from("short", 2000, 0.03593, 3.5339, 0.03756)
    assert 0.003 < m < 0.004
    assert mg.liq_price("short", 2000, 0.03593, 3.5339 + 4.9992, m) == pytest.approx(0.04005, rel=2e-4)


def test_long_formula_roundtrip():
    m = 0.004
    liq = mg.liq_price("long", 0.1, 54000, 108, m)
    assert liq < 54000
    assert mg.mmr_from("long", 0.1, 54000, 108, liq) == pytest.approx(m, abs=1e-9)
    assert mg.margin_for("long", 0.1, 54000, liq, m) == pytest.approx(108)


def test_evening_strk_copy_was_liquidated_before_its_stop_and_topup_fixes_it():
    """Копия 22:47: шорт 24 919 по 0.03968 на 20x (маржа 49.44), SL 0.042 — ликвидация ~0.0415 ближе стопа."""
    q, e, M = 24919.348, 0.03968, 49.44
    liq = mg.liq_price("short", q, e, M, 0.0036)
    assert liq < 0.042
    assert not mg.liq_ok("short", e, liq, 0.042)
    add = mg.topup("short", q, e, M, liq, 0.042)
    assert 30 < add < 60
    m = mg.mmr_from("short", q, e, M, liq)
    new_liq = mg.liq_price("short", q, e, M + add, m)
    assert mg.liq_ok("short", e, new_liq, 0.042)
    assert (new_liq - e) >= 1.5 * (0.042 - e) * 0.999


def test_topup_zero_when_fine_or_unknown():
    assert mg.topup("short", 1000, 0.04, 2.0, 0.05, 0.041) == 0.0          # ликвидация далеко за стопом
    assert mg.topup("short", 1000, 0.04, 2.0, 0.0405, None) == 0.0         # стопа нет — судить не о чем
    assert mg.topup("short", 1000, 0.04, 2.0, None, 0.041) == 0.0          # ликвидацию биржа не дала
    assert mg.topup("long", 0.1, 54000, 108, 53000, 54500) == 0.0          # SL в прибыли (безубыток)


def test_long_topup_moves_liquidation_below_stop():
    q, e, M, m = 0.1, 54000.0, 108.0, 0.004                                  # 50x
    liq = mg.liq_price("long", q, e, M, m)
    sl = 53300.0                                                             # 1.3% — ближе ликвидации ~1.6%? нет:
    need = mg.need_dist("long", e, sl)
    assert need == pytest.approx(max(1.5 * 700 / 54000, 700 / 54000 + 0.005))
    add = mg.topup("long", q, e, M, liq, sl)
    assert add > 0
    new_liq = mg.liq_price("long", q, e, M + add, mg.mmr_from("long", q, e, M, liq))
    assert mg.liq_ok("long", e, new_liq, sl)


@pytest.mark.parametrize("side,entry,sl,cap,expect", [
    ("short", 0.03968, 0.0417, 20, 11),      # STRK 22:47: стоп 5.1% → 11x вместо 20x Раста
    ("short", 0.03968, None, 20, 20),        # стопа ещё нет — его плечо
    ("long", 54146.6, 53700, 50, 43),        # BTC 22:04: стоп 0.8% → 43x (у Раста 60x, у нас потолок 50x)
    ("long", 54000, 56000, 50, 50),          # SL в прибыли — ограничение только запасом 0.5%
    ("short", 100, 300, 20, 1),              # стоп в 3 раза выше — плечо 1x
])
def test_leverage_from_stop(side, entry, sl, cap, expect):
    lev = mg.lev_for_sl(side, entry, sl, cap)
    assert lev == expect
    # проверка смыслом: свежая позиция на этом плече (m=1%) ликвидируется не ближе требуемого
    if sl:
        q = 1.0
        liq = mg.liq_price(side, q, entry, q * entry / lev, mg.MMR_EST)
        assert liq is None or lev == 1 or mg.liq_ok(side, entry, liq, sl)   # 1x не хватает — долив маржи


def test_emergency_stop_caps_loss_and_stays_inside_liquidation():
    q, e, eq = 25000.0, 0.04, 400.0                     # $1000 номинала, 20x
    liq = mg.liq_price("short", q, e, q * e / 20, 0.004)
    sl = mg.emergency_sl("short", q, e, eq, liq)
    assert e < sl < liq
    assert (sl - e) * q <= 0.15 * eq + 1e-6             # убыток не больше 15% капитала
    assert (sl - e) <= 0.6 * (liq - e) + 1e-12          # и не дальше 60% пути до ликвидации
    # маленькая позиция: держит только потолок по ликвидации
    sl2 = mg.emergency_sl("long", 0.01, 54000, 400, 53000)
    assert 53000 < sl2 < 54000
    assert sl2 == pytest.approx(54000 - 0.6 * 1000)


def test_emergency_stop_when_price_already_beyond_level():
    sl = mg.emergency_sl("short", 25000, 0.04, 400, None, price=0.0450)     # уже −$125 > 15% от 400
    assert sl == pytest.approx(0.0450 * 1.005)
    sl = mg.emergency_sl("long", 1, 100, 10, None, price=80)
    assert sl == pytest.approx(80 * 0.995)
    assert mg.emergency_sl("long", 1, 100, 0, None) is None
