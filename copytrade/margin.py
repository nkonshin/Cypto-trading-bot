"""Ликвидация изолированной копии против её стопа. Чистые функции.

03.12: Раст ставит SL у самой своей ликвидации (и доливает маржу, когда отодвигает стоп), а копия входит позже,
по цене хуже, и с тем же плечом — её ликвидация оказывалась ближе стопа: копию STRK ликвидировало раньше, чем
сработал бы SL (вся маржа). Отсюда:
• плечо копии — такое, чтобы ликвидация была заметно дальше стопа (`lev_for_sl`);
• стоп сдвинули дальше ликвидации — долить маржу (`topup`);
• у копии нет стопа — аварийный стоп с ограниченным убытком (`emergency_sl`).

Формула ликвидации изолированной позиции (проверена на демо BingX 04.12, совпадение до 0.01%):
    шорт: liq = (M + Q·E) / (Q·(1 + m)),   лонг: liq = (Q·E − M) / (Q·(1 − m))
M — маржа позиции, Q — объём, E — вход, m — ставка поддерживающей маржи (берём из ответа биржи: `mmr_from`).
"""
from __future__ import annotations

import math
from typing import Optional

LIQ_SL_RATIO = 1.5      # ликвидация копии от входа — не ближе 1.5 расстояния до стопа…
LIQ_GAP_MIN = 0.005     # …и не ближе чем на 0.5% цены за стопом (проскальзывание стоп-маркета на всплеске)
MMR_EST = 0.01          # поддерживающая маржа до ответа биржи (у BingX 0.4–1% для наших объёмов) — с запасом
MAX_LOSS_FRAC = 0.15    # аварийный стоп копии без стопа: убыток не больше 15% капитала…
EMERGENCY_LIQ_FRAC = 0.6  # …и не дальше 60% пути до ликвидации (тогда ликвидация ≥ 1.5 расстояния до него — долив не нужен)
TOPUP_EXTRA = 1.03      # доливаем на 3% больше расчёта: ставка m на бирже ступенчатая


def _sign(side: str) -> int:
    return 1 if side == "long" else -1


def adverse(side: str, entry: float, price: float) -> float:
    """Доля движения цены против позиции от входа до price (отрицательная — в сторону прибыли)."""
    return (entry - price) / entry * _sign(side)


def need_dist(side: str, entry: float, sl: Optional[float]) -> float:
    """Минимальное расстояние ликвидации от входа (доля цены) при данном стопе."""
    d = max(0.0, adverse(side, entry, sl)) if sl else 0.0
    return max(LIQ_SL_RATIO * d, d + LIQ_GAP_MIN)


def liq_ok(side: str, entry: float, liq: Optional[float], sl: Optional[float]) -> bool:
    if liq is None or liq <= 0 or not sl:
        return True
    return adverse(side, entry, liq) >= need_dist(side, entry, sl) - 1e-9


def lev_for_sl(side: str, entry: float, sl: Optional[float], cap: int, mmr: float = MMR_EST) -> int:
    """Наибольшее целое плечо ≤ cap, при котором ликвидация свежей позиции не ближе need_dist.
    Свежая изолированная позиция: liq_dist ≈ 1/L − m (лонг) и чуть меньше у шорта — берём с запасом m."""
    cap = max(1, int(cap))
    if not sl or entry <= 0:
        return cap
    need = need_dist(side, entry, sl)
    lev = math.floor(1.0 / (need + mmr + 1e-12))
    return max(1, min(cap, lev))


def mmr_from(side: str, qty: float, entry: float, margin: float, liq: float) -> float:
    """Ставка поддерживающей маржи, при которой формула даёт ровно ту ликвидацию, что показывает биржа."""
    if qty <= 0 or entry <= 0 or liq <= 0:
        return MMR_EST
    if side == "short":
        m = (margin + qty * entry) / (qty * liq) - 1
    else:
        m = 1 - (qty * entry - margin) / (qty * liq)
    return min(max(m, 0.0), 0.05)


def liq_price(side: str, qty: float, entry: float, margin: float, m: float) -> Optional[float]:
    if qty <= 0:
        return None
    if side == "short":
        return (margin + qty * entry) / (qty * (1 + m))
    p = (qty * entry - margin) / (qty * (1 - m))
    return p if p > 0 else None


def margin_for(side: str, qty: float, entry: float, liq: float, m: float) -> float:
    """Маржа, при которой ликвидация будет ровно liq."""
    if side == "short":
        return qty * liq * (1 + m) - qty * entry
    return qty * entry - qty * liq * (1 - m)


def topup(side: str, qty: float, entry: float, margin: float, liq: Optional[float], sl: Optional[float]) -> float:
    """Сколько USDT долить, чтобы ликвидация ушла за стоп с запасом (0 — не нужно / не о чем судить)."""
    if not sl or liq is None or liq <= 0 or qty <= 0 or entry <= 0 or liq_ok(side, entry, liq, sl):
        return 0.0
    m = mmr_from(side, qty, entry, margin, liq)
    target = entry * (1 - _sign(side) * need_dist(side, entry, sl))
    if target <= 0:                                   # лонг со стопом почти у нуля — ликвидации не бывает
        target = entry * 0.001
    want = margin_for(side, qty, entry, target, m) * TOPUP_EXTRA
    return math.ceil(max(0.0, want - margin) * 100) / 100


def emergency_sl(side: str, qty: float, entry: float, equity: float, liq: Optional[float],
                 price: Optional[float] = None) -> Optional[float]:
    """Аварийный стоп копии, у которой нет стопа: убыток ≤ MAX_LOSS_FRAC капитала и не дальше
    EMERGENCY_LIQ_FRAC пути до ликвидации. Цена уже за этим уровнем — стоп на 0.5% за текущей ценой."""
    if qty <= 0 or entry <= 0 or not equity or equity <= 0:
        return None
    d = MAX_LOSS_FRAC * equity / (qty * entry)
    if liq and liq > 0:
        ld = adverse(side, entry, liq)
        if ld > 0:
            d = min(d, EMERGENCY_LIQ_FRAC * ld)
    sl = entry * (1 - _sign(side) * d)
    if price and adverse(side, entry, price) >= d:        # уже хуже уровня — ограничить дальнейший убыток
        sl = price * (1 - _sign(side) * LIQ_GAP_MIN)
    return sl if sl > 0 else None
