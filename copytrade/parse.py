"""Разбор распознанного текста панели позиции. Чистые функции, координаты вырезки 1:1.

Раскладка (эталон Twitch 1720×720, панель (275,428); кадр Kick приводится к тому же масштабу): строка вкладок y≈4, карточка: монета y≈53, бейдж стороны +13,
подпись «Positions (BTC)» +30 и ряд значений [объём, маржа, ratio] под ней, «Average Position Price» +57
и ряд [средняя, mark, liq] под ней.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from copytrade.model import Box, Pos

NUM_CONF = 0.9
_NUM = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")
_TAB = re.compile(r"(?i)p\w{4,9}\s*\(\s*(\d{1,2}|[oO])\s*\)")   # «Position(o)» — ноль, прочитанный буквой
_SYMBOL = re.compile(r"^[A-Z0-9]{2,15}USDT$")
_UNIT = re.compile(r"(?i)ion\w*\s*\(\s*([A-Za-z0-9]{2,10})\s*\)")
# цена TP/SL — число прямо перед своей суммой «($…)», либо «--», если не задано
# OCR иногда читает «$» как «5»/«S»: «(583.86)» вместо «($83.66)»
# 03.12 Kick: «$» читается и как «3»/«8» — «53,300.0(358.33)»; цена — любое число перед «(», дальше её проверяет сумма
_TPSL_TOKEN = re.compile(r"(\d[\d.,]*)(?=\(-?[$S5s38]?\d)|(?<![\d.,$])[-—–]{1,2}(?![\d])")   # «--» бывает «-»


def norm(text: str) -> str:
    return text.replace("（", "(").replace("）", ")").replace("，", ",").strip()


def parse_number(text: str) -> Optional[float]:
    """Число из начала текста в строгом формате (59,571.7 / 0.2000). «54,3210» — None."""
    token = norm(text).split(" ")[0] if text else ""
    token = re.sub(r"^[^\d]+", "", token)
    token = re.sub(r"[^\d.,]+.*$", "", token)
    if not token or not _NUM.fullmatch(token):
        return None
    if re.match(r"^0\d", token):          # «04000» — потерянная точка, не 4000
        return None
    return float(token.replace(",", ""))


def parse_price(token: str, mark: Optional[float] = None) -> Optional[float]:
    """Строго, как parse_number. Если OCR испортил разделители («59.600.0», «59.6000»), берём только цифры
    и ставим десятичную точку на 0/1/2 знака: соседние трактовки отличаются в 10 раз, поэтому в коридор
    ±50% от рынка попадает максимум одна — её и берём."""
    strict = parse_number(token)
    if mark is None:
        return strict
    band = lambda v: 0.5 * mark < v < 1.5 * mark
    if strict is not None and band(strict):
        return strict
    digits = re.sub(r"\D", "", token)
    if not digits:
        return None
    ok = [int(digits) / 10 ** d for d in (0, 1, 2) if band(int(digits) / 10 ** d)]
    return ok[0] if len(ok) == 1 else None


def parse_tpsl(text: str, mark: Optional[float] = None):
    """«54,321.0($1,050.14)/59,750.0($35.66)» → (54321.0, 59750.0); «--/--» → (None, None); мусор → None."""
    t = norm(text).replace(" ", "")
    found = list(_TPSL_TOKEN.finditer(t))
    tokens = [m.group(1) or "--" for m in found]
    if len(tokens) == 1 and tokens[0] != "--" and t.count("/") == 1:
        # короткое «--» OCR иногда теряет: «/60,600.0($189.62)» — TP нет; «54,321.0($929.24)/» — SL нет
        before, after = t.split("/")
        if re.fullmatch(r"[-—–]*", before) and found[0].start() > t.index("/"):
            tokens = ["--", tokens[0]]
        elif re.fullmatch(r"[-—–]*[>)）]*", after) and found[0].start() < t.index("/"):
            tokens = [tokens[0], "--"]
    if len(tokens) != 2:
        return None
    return _prices(tokens, mark)


def _prices(tokens, mark):
    out = []
    for tok in tokens:
        if tok == "--":
            out.append(None)
            continue
        v = parse_price(tok, mark)
        if v is None:
            return None
        out.append(v)
    return tuple(out)


_PRICE_AMOUNT = re.compile(r"(\d[\d.,]*)\(-?([$S5s38]?)([\d.,]*\d)")


def _amounts(prefix: str, amt_tok: str) -> list:
    """Кандидаты суммы из «($59.08)»: «$», прочитанный цифрой («(525.92)»), может быть и частью суммы."""
    cands = []
    for tok in {amt_tok, (prefix + amt_tok) if prefix.isdigit() else amt_tok}:
        strict = parse_number(tok)
        if strict is not None:
            cands.append(strict)
        digits = re.sub(r"\D", "", tok)
        if digits:
            cands.append(int(digits) / 100)
    return cands


def _amount_ok(price: float, avg: float, size: float, cands: list) -> bool:
    expected = abs(price - avg) * size
    return any(abs(c - expected) <= max(0.05, expected * 0.003) for c in cands)


def tpsl_text_seen(text: str) -> bool:
    """В тексте есть «цена(сумма)» — это строка TP/SL со стопами, а не кнопки и не чужой текст."""
    return bool(_PRICE_AMOUNT.search(norm(text).replace(" ", "")))


def tpsl_verdicts(text: str, mark: Optional[float], avg: Optional[float], size: Optional[float]) -> dict:
    """Сверка каждой цены TP/SL с её суммой в скобках: сумма = |цена − средняя| × объём (BitBase пишет ровно её:
    «60,600.0($189.62)» при SHORT 0.2 по 59 651.9). → {цена: "ok" | "bad" | "unknown"}.
    OCR читает «$» как «5»/«S» и путает разделители, поэтому кандидатов несколько; у суммы всегда 2 знака."""
    out = {}
    for price_tok, prefix, amt_tok in _PRICE_AMOUNT.findall(norm(text).replace(" ", "")):
        v = parse_price(price_tok, mark)
        if v is None:
            continue
        if not (avg and size):
            out.setdefault(v, "unknown")
            continue
        cands = _amounts(prefix, amt_tok)
        if not cands:
            out.setdefault(v, "unknown")
        elif _amount_ok(v, avg, size, cands):
            out[v] = "ok"
        else:
            out.setdefault(v, "bad")
    return out


# Цифры цены, которые OCR на этом шрифте путает: 01.12 SL 60,600 читался 60,400; 03.12 54,650 — 54,450.
_DIGIT_SWAPS = {"4": "6", "6": "4"}


def tpsl_fix(text: str, mark: Optional[float], avg: Optional[float], size: Optional[float]) -> dict:
    """{прочитанная цена: верная} для цен, не сошедшихся со своей суммой, когда замена ровно одной цифры из
    известной путаницы OCR (4↔6) даёт цену, сходящуюся с суммой, — и такая замена единственная."""
    out = {}
    if not (avg and size):
        return out
    for price_tok, prefix, amt_tok in _PRICE_AMOUNT.findall(norm(text).replace(" ", "")):
        v = parse_price(price_tok, mark)
        cands = _amounts(prefix, amt_tok)
        if v is None or not cands or _amount_ok(v, avg, size, cands):
            continue
        s = f"{v:.1f}"
        fixes = {float(s[:i] + _DIGIT_SWAPS[ch] + s[i + 1:]) for i, ch in enumerate(s) if ch in _DIGIT_SWAPS}
        fixes = [f for f in fixes if _amount_ok(f, avg, size, cands)]
        if len(fixes) == 1:
            out[v] = fixes[0]
    return out


def tpsl_lone(text: str, mark: Optional[float], side: str, avg: Optional[float], size: Optional[float]):
    """Строка, где OCR потерял «--/» целиком: «60.600.0($189.62)>». Если в ней ровно одна цена, она сошлась со
    своей суммой, а вокруг нет других цифр — вторая цена не задана; TP это или SL — по стороне от рынка.
    → (tp, sl) | None."""
    t = norm(text).replace(" ", "")
    found = _PRICE_AMOUNT.findall(t)
    if len(found) != 1 or mark is None:
        return None
    price_tok, prefix, amt_tok = found[0]
    whole = re.search(re.escape(price_tok) + r"\(" + re.escape(prefix) + re.escape(amt_tok) + r"\)?", t)
    if whole is None or re.search(r"\d", t[:whole.start()] + t[whole.end():]):
        return None
    v = parse_price(price_tok, mark)
    if v is None or tpsl_verdicts(t, mark, avg, size).get(v) != "ok":
        return None
    is_sl = v > mark if side == "short" else v < mark
    return (None, v) if is_sl else (v, None)


def valid_tpsl(side: str, mark: Optional[float], tp: Optional[float], sl: Optional[float]) -> bool:
    """TP по ту сторону рынка, где прибыль, SL — где убыток (иначе ордер уже бы сработал)."""
    if mark is None:
        return False
    for v in (tp, sl):
        if v is not None and not (0.5 * mark < v < 1.5 * mark):
            return False
    if side == "short":
        return (tp is None or tp < mark) and (sl is None or sl > mark)
    return (tp is None or tp > mark) and (sl is None or sl < mark)


def _row_below(boxes: Iterable[Box], label: Box, dy=(5, 18)) -> list:
    return sorted((b for b in boxes if label.y + dy[0] <= b.y <= label.y + dy[1]), key=lambda b: b.x)


def _num_in(row, x_from, x_to, min_conf=NUM_CONF) -> Optional[float]:
    for b in row:
        if x_from <= b.x < x_to and b.conf >= min_conf:
            v = parse_number(b.text)
            if v is not None:
                return v
    return None


def parse_tab(boxes) -> Optional[int]:
    for b in boxes:
        if b.y < 20:
            m = _TAB.search(norm(b.text))
            if m:
                return 0 if m.group(1) in "oO" else int(m.group(1))
    return None


def find_cards(boxes) -> list:
    cards = []
    for b in boxes:
        t = norm(b.text).upper()
        if "ERPETUAL" in t or "PERP" in t:
            sym = re.sub(r"[^A-Z0-9]", "", t.split("PERP")[0] if "PERP" in t else t.split("ERPETUAL")[0])
            sym = re.sub(r"US[DO0Q][T7I1]$", "USDT", sym)      # частый сбой OCR: «BTCUSOT»
            cards.append((b, sym))
    return sorted(cards, key=lambda c: c[0].y)


_LEV = re.compile(r"(\d{1,3})\s*[xXхХ]")


def parse_form(header_boxes, lev_boxes):
    """(монета формы ордера | None, плечо формы | None)."""
    sym = None
    for b in header_boxes:
        t = re.sub(r"[^A-Z0-9]", "", norm(b.text).upper().split("PERP")[0])
        t = re.sub(r"US[DO0Q][T7I1]$", "USDT", t)
        if _SYMBOL.match(t):
            sym = t
            break
    lev = None
    for b in lev_boxes:
        m = _LEV.search(norm(b.text))
        if m and b.conf >= 0.8 and 1 <= int(m.group(1)) <= 125:
            lev = int(m.group(1))
    return sym, lev


def vote(values) -> Optional[float]:
    """Значение, за которое ≥2 чтений, если у него нет равного соперника; иначе None."""
    counts = {}
    for v in values:
        if v is not None:
            counts[v] = counts.get(v, 0) + 1
    if not counts:
        return None
    best = max(counts.values())
    winners = [v for v, c in counts.items() if c == best]
    return winners[0] if best >= 2 and len(winners) == 1 else None


def _size_row(boxes, sym_box: Box, symbol: str):
    """(объём, маржа, причина) из ряда под «Positions (BTC)»; при ошибке объём и маржа — None."""
    if not _SYMBOL.match(symbol):
        return None, None, f"монета не распознана: {symbol!r}"
    base = symbol[:-4]
    cy = sym_box.y
    size_label = next((b for b in boxes if cy + 20 <= b.y <= cy + 40 and b.x < 60), None)
    if size_label is None:
        return None, None, "нет подписи объёма"
    unit = re.sub(r"[^A-Z0-9]", "", norm(size_label.text).upper().split("(")[-1])
    if base not in unit and ("CONT" in unit or "USDT" in unit or "张" in size_label.text):
        return None, None, f"объём не в монетах ({unit})"
    row = _row_below(boxes, size_label)
    # порог ниже общего: «0.4000» часто приходит с conf 0.84; от ошибок защищает сверка с плечом / голосование
    return _num_in(row, 0, 60, 0.75), _num_in(row, 90, 200, 0.85), ""


def _voted(size, size_votes):
    """Объём, подтверждённый ≥2 чтениями (чтение панели + дополнительные вырезки), иначе (None, причина)."""
    votes = [size] + list(size_votes)
    size = vote(votes)
    return (size, "") if size is not None else (None, f"объём не подтверждён двумя чтениями ({votes})")


def parse_card(boxes, sym_box: Box, symbol: str, size_x4: Optional[float] = None, form_lev: Optional[int] = None,
               size_votes: Optional[list] = None):
    """(Pos без стороны/TP-SL | None, причина). Объём, средняя и маржа обязаны сходиться в стандартное плечо —
    это главная защита от ошибок OCR («0.4000» → «04000»)."""
    size, margin, why = _size_row(boxes, sym_box, symbol)
    if why:
        return None, why
    cy = sym_box.y
    avg_label = next((b for b in boxes if cy + 45 <= b.y <= cy + 70 and b.x < 60 and "aver" in b.text.lower()), None)
    if avg_label is None:
        return None, "нет подписи средней цены"
    row2 = _row_below(boxes, avg_label)
    avg = _num_in(row2, 0, 60, 0.85)
    mark = _num_in(row2, 90, 200, 0.85)
    if size_votes is not None:
        # объём читается несколькими вырезками; принимаем, только если ≥2 чтения совпали
        size, why = _voted(size, size_votes)
        if size is None:
            return None, why
    elif size_x4 is not None:
        if size is not None and abs(size - size_x4) > 1e-9:
            return None, f"объём прочитан по-разному ({size} и {size_x4})"
        size = size_x4
    if size is None or size <= 0:
        return None, "объём не прочитан"
    if avg is None:
        return None, "средняя цена не прочитана"
    if margin is None:
        return None, "маржа не прочитана"
    if mark is not None and not (0.7 * avg < mark < 1.3 * avg):
        mark = None
    if form_lev:
        # плечо из формы известно: номинал/маржа обязаны сходиться именно с ним (добавленная маржа — ниже)
        implied = size * avg / margin
        if not (0.5 * form_lev <= implied <= 1.12 * form_lev):
            return None, f"объём/цена/маржа не сходятся с плечом {form_lev}x ({size} × {avg} / {margin})"
        return Pos(symbol=symbol, side="", size=size, avg=avg, margin=margin, mark=mark, lev=form_lev), ""
    pos = Pos(symbol=symbol, side="", size=size, avg=avg, margin=margin, mark=mark)
    if pos.leverage is None:
        return None, f"объём/цена/маржа не сходятся ({size} × {avg} / {margin})"
    return pos, ""


def parse_card_cut(boxes, sym_box: Box, symbol: str, size_votes: Optional[list] = None):
    """Карточка, обрезанная снизу: только объём и маржа → (Pos без стороны, средней и TP/SL | None, причина).
    Без size_votes — быстрое чтение одной вырезкой (для сверки с уже известной позицией)."""
    size, margin, why = _size_row(boxes, sym_box, symbol)
    if why:
        return None, why
    if size_votes is not None:
        size, why = _voted(size, size_votes)
        if size is None:
            return None, why
    if size is None or size <= 0:
        return None, "объём не прочитан"
    if margin is None:
        return None, "маржа не прочитана"
    return Pos(symbol=symbol, side="", size=size, margin=margin), ""


def parse_balance(boxes) -> Optional[float]:
    for b in boxes:
        t = norm(b.text).replace(" ", "")
        if "USDT" in t.upper() and b.conf >= NUM_CONF:
            v = parse_number(t.upper().split("USDT")[0])
            if v is not None:
                return v
    return None
