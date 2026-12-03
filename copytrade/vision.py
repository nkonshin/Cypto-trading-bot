"""Распознавание кадра стрима: вырезки → RapidOCR → разбор → Reading. Плюс детектор изменений панели."""
from __future__ import annotations

import math
import os
import re
import time
from dataclasses import dataclass, replace
from typing import NamedTuple, Optional

import cv2
import numpy as np

from copytrade.model import Box, Pos, Reading
from copytrade.parse import (find_cards, parse_balance, parse_card, parse_card_cut, parse_form, parse_number,
                             parse_tab, parse_tpsl, tpsl_fix, tpsl_lone, tpsl_text_seen, tpsl_verdicts, valid_tpsl,
                             vote)

# Следующая карточка ищется в окне под строкой монеты предыдущей: её строка монеты на +124 (у позиции без
# стопов нет строки TP/SL — карточка короче) или на +149 (со строкой TP/SL).
NEXT_FROM, NEXT_H = 110, 125
CARD_FULL_H = 82                             # от строки монеты до низа ряда средней цены
CUT_MIN_H = 56                               # обрезанная карточка: видно хотя бы строку объёма и маржи
_BUTTONS = (re.compile(r"(?i)clo"), re.compile(r"(?i)rev[eo]r"))   # «Close Position», «Reverse»
ANCHOR_MIN_SCORE = 0.8
SIZE_W, SIZE_H = 70, 16                      # вырезка значения объёма: от левого края панели; dx, dy — в Layout
PANEL_SCALE, TPSL_SCALE, BAL_SCALE = 2, 4, 3
# строка TP/SL: (масштаб OCR, сдвиг по y) — по очереди, до первого чтения, где цена сошлась со своей суммой.
# Мелкий шрифт в цвете: одно и то же чтение рушится от сдвига на пиксель или масштаба 1.375 вместо 1.38.
TPSL_TRIES = ((TPSL_SCALE, 0), (3, 0), (5, 0), (6, 0), (4, -2), (4, 2))
PAD = 16
_ASSETS = os.path.join(os.path.dirname(__file__), "assets")


@dataclass(frozen=True)
class Layout:
    """Раскладка сцены стрима. Кадр приводится к size, и тогда панель позиций в нём того же масштаба, что
    в эталоне Twitch: отступы внутри карточки (монета → объём → средняя → TP/SL, шаг карточек) одинаковые,
    и разбор текста (parse.py) работает на обеих площадках без изменений.
    Панель «плавает» по вертикали, когда Раст меняет форму ордера, поэтому всё отсчитывается от якоря —
    надписи вкладок; balance / form_* / panel_bottom на экране не двигаются."""
    name: str
    size: tuple                    # (w, h) приведённого кадра
    template: str                  # картинка якоря в assets/
    anchor_at: tuple               # где якорь стоит в эталоне
    anchor_search: tuple           # где его искать (x, y, w, h): левая колонка целиком
    panel: tuple                   # вкладки + первая карточка до ряда средней цены (эталон)
    panel_bottom: int              # ниже карточек уже нет (баланс / нижнее меню приложения)
    card_pitch: int                # шаг карточек позиций по вертикали
    balance: tuple                 # «Assets Value»
    form_header: Optional[tuple]   # «BTCUSDT Perpetual» над формой ордера; None — не видно
    form_lev: Optional[tuple]      # «Isolated  50X» в форме ордера; None — не видно
    tpsl: tuple                    # строка TP/SL: (dx от левого края панели, dy от строки монеты, w, h)
    mask_x: tuple                  # детектор изменений: с какого x скрывать PnL / маржу-mark-liq / суммы TP-SL
    cut_last: bool                 # последнюю карточку можно читать обрезанной снизу
    size_dy: int                   # вырезка значения объёма: от строки монеты (выше — заденет подпись «(BTC)»)
    scales: Optional[tuple] = None  # Kick: масштаб панели ищется в этом диапазоне; size/anchor_search/
    #                                 panel_bottom/balance тогда — в координатах исходного кадра 1920×1080,
    #                                 anchor_at = (0, 0), panel — от якоря
    size_dx: int = 0               # вырезка объёма: отступ от левого края панели (Kick — за рамкой карточки)


# Twitch (до 30.11.2026): ультраширокая сцена 1720×720, эталон — кадр short_btc_a.
TWITCH = Layout("twitch", (1720, 720), "tabs_anchor.png", (395, 431), (250, 60, 410, 600), (275, 428, 350, 140),
                625, 149, (275, 622, 200, 50), (280, 95, 120, 16), (420, 145, 200, 25), (165, 84, 185, 18),
                (240, 110, 260), False, 38)
# Kick (с 30.11.2026): сцена 16:9, панель BitBase крупнее, чем на Twitch, и Раст меняет её масштаб (30.11 —
# 1.38, 02.12 — 1.26). Масштаб ищется по якорю, кадр сжимается на него — шрифт и вертикальные отступы
# совпадают с Twitch. Левый край панели — на 130 px левее якоря, чтобы колонки легли в те же диапазоны x, что
# и на Twitch (маржа ≈ 97–107, правая колонка ≥ 212). Нижние карточки уходят под меню приложения
# (Home/Markets/Trade) — последняя читается обрезанной.
KICK = Layout("kick", (1920, 1080), "tabs_anchor_kick.png", (0, 0), (300, 40, 460, 860), (-130, -3, 367, 140),
              864, 149, (15, 920, 380, 85), None, None, (66, 84, 296, 18), (170, 90, 160), True, 40,
              scales=(1.10, 1.56), size_dx=10)
# У Kick ширина панели и строки TP/SL — в пикселях исходного кадра (окно BitBase ≈ 357 px, вырезка чуть шире):
# в приведённом кадре она 367/масштаб; правее — уже график, его текст ломает разбор строки TP/SL.
_TEMPLATES = {}
_KICK_SCALE = {"s": 1.38, "fail_at": 0.0}   # последний найденный масштаб; когда в последний раз не нашли вовсе
# Масштаб панели при зуме браузера 100% (02.12) и другие шаги зума. Уточнённый масштаб «дрожит» на ±0.3%, а
# OCR от этого ломается (1.3825 вместо 1.38 — «средняя цена не прочитана»), поэтому он притягивается к сетке.
KICK_ZOOMS = tuple(round(1.255 * z, 4) for z in (0.8, 0.9, 1.0, 1.1, 1.25))
KICK_USED_W = 800                           # правее (raw px) — уже графики: поиск якоря до 760, баланс до 395
RESCAN_EVERY = 20.0                         # панели нет ни в каком масштабе — полный перебор не чаще раза в 20 с


def layout_for(frame: np.ndarray) -> Layout:
    h, w = frame.shape[:2]
    return TWITCH if w / h > 2.0 else KICK


def to_ref(frame: np.ndarray, layout: Optional[Layout] = None) -> np.ndarray:
    W, H = (layout or layout_for(frame)).size
    h, w = frame.shape[:2]
    return frame if (w, h) == (W, H) else cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA)


def _template(layout: Layout) -> np.ndarray:
    if layout.template not in _TEMPLATES:
        _TEMPLATES[layout.template] = cv2.imread(os.path.join(_ASSETS, layout.template), cv2.IMREAD_GRAYSCALE)
    return _TEMPLATES[layout.template]


def _match(gray: np.ndarray, tpl: np.ndarray):
    if gray.shape[0] < tpl.shape[0] or gray.shape[1] < tpl.shape[1]:
        return 0.0, (0, 0)
    _, score, _, loc = cv2.minMaxLoc(cv2.matchTemplate(gray, tpl, cv2.TM_CCOEFF_NORMED))
    return score, loc


_SCALED: dict = {}


def _scaled(tpl: np.ndarray, k: float) -> np.ndarray:
    key = (id(tpl), round(float(k), 5))
    out = _SCALED.get(key)
    if out is None:
        out = cv2.resize(tpl, None, fx=k, fy=k, interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
        if len(_SCALED) > 400:
            _SCALED.clear()
        _SCALED[key] = out
    return out


def kick_scale(full: np.ndarray, now: Optional[float] = None) -> Optional[float]:
    """Масштаб панели на кадре Kick 1920×1080 (во сколько раз она крупнее эталона Twitch) или None.
    Сначала проверяется прежний масштаб (один поиск), при промахе — перебор по половинному кадру и уточнение."""
    now = now or time.time()
    x, y, w, h = KICK.anchor_search
    g = cv2.cvtColor(full[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY)
    tpl = _template(KICK)
    if _match(g, _scaled(tpl, _KICK_SCALE["s"]))[0] >= ANCHOR_MIN_SCORE:
        return _KICK_SCALE["s"]
    if now - _KICK_SCALE["fail_at"] < RESCAN_EVERY:
        return None
    half = cv2.resize(g, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    lo, hi = KICK.scales
    coarse = max(np.arange(lo, hi, 0.01), key=lambda k: _match(half, _scaled(tpl, k / 2))[0])
    _, (ax, ay) = _match(g, _scaled(tpl, coarse))
    # уточнение — по тому, что важно для чтения: участок у якоря, сжатый на k, против исходного шаблона
    th, tw = tpl.shape
    crop = g[max(0, ay - 12):ay + int(th * coarse) + 12, max(0, ax - 12):ax + int(tw * coarse) + 12]

    def fit(k):
        return _match(cv2.resize(crop, None, fx=1 / k, fy=1 / k, interpolation=cv2.INTER_AREA), tpl)[0]
    score, k = max((fit(k), round(float(k), 4)) for k in np.arange(coarse - 0.02, coarse + 0.021, 0.0025))
    near = min(KICK_ZOOMS, key=lambda z: abs(z - k))
    if abs(near - k) <= near * 0.012:     # шаги зума браузера: 1.38 и 1.255 — это 110% и 100%
        k, score = near, fit(near)
    if score >= ANCHOR_MIN_SCORE:
        _KICK_SCALE["s"] = k
        return k
    _KICK_SCALE["fail_at"] = now
    return None


class Geo(NamedTuple):
    """Кадр, приведённый к масштабу эталона, и где на нём панель."""
    layout: Layout
    frame: np.ndarray
    panel: Optional[tuple]          # (x, y, w, h): вкладки + первая карточка; None — панели не видно
    bottom: int                     # ниже карточек нет
    balance: tuple                  # «Assets Value»
    scale: float
    tpsl: tuple                     # строка TP/SL: (dx от левого края панели, dy от строки монеты, w, h)


def geometry(raw: np.ndarray) -> Geo:
    L = layout_for(raw)
    if L.scales is None:
        f = to_ref(raw, L)
        off = locate(f, L)
        panel = None if off is None else (L.panel[0] + off[0], L.panel[1] + off[1], L.panel[2], L.panel[3])
        return Geo(L, f, panel, L.panel_bottom, L.balance, 1.0, L.tpsl)
    full = to_ref(raw, L)
    found = kick_scale(full)
    k = found or _KICK_SCALE["s"]
    # всё, что читается на Kick (панель, баланс), — в левых KICK_USED_W px: сжимаем только их (при 5 кадр/с
    # сжатие всего кадра съедало ~20 мс на каждый кадр детектора изменений)
    f = cv2.resize(full[:, :KICK_USED_W], None, fx=1 / k, fy=1 / k, interpolation=cv2.INTER_AREA)
    sc = lambda r: tuple(int(round(v / k)) for v in r)
    panel = None
    if found is not None:
        x, y, w, h = sc(L.anchor_search)
        score, (ax, ay) = _match(cv2.cvtColor(f[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY), _template(L))
        if score >= ANCHOR_MIN_SCORE:
            panel = (ax + x + L.panel[0], ay + y + L.panel[1], int(L.panel[2] / k), L.panel[3])
    dx, dy, tw, th = L.tpsl
    return Geo(L, f, panel, int(L.panel_bottom / k), sc(L.balance), k, (dx, dy, int(tw / k), th))


def locate(frame: np.ndarray, layout: Layout = TWITCH):
    """Сдвиг панели относительно эталона: (dx, dy) или None, если панели не видно."""
    x, y, w, h = layout.anchor_search
    g = cv2.cvtColor(frame[y:y + h, x:x + w], cv2.COLOR_BGR2GRAY)
    res = cv2.matchTemplate(g, _template(layout), cv2.TM_CCOEFF_NORMED)
    _, score, _, loc = cv2.minMaxLoc(res)
    if score < ANCHOR_MIN_SCORE:
        return None
    return loc[0] + x - layout.anchor_at[0], loc[1] + y - layout.anchor_at[1]


def _prep(crop: np.ndarray, scale: int) -> np.ndarray:
    """Увеличить, взять максимум по каналам (цветной текст светлеет), нормализовать, инвертировать."""
    c = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    g = cv2.normalize(c.max(axis=2), None, 0, 255, cv2.NORM_MINMAX)
    g = cv2.cvtColor(255 - g, cv2.COLOR_GRAY2BGR)
    return cv2.copyMakeBorder(g, PAD, PAD, PAD, PAD, cv2.BORDER_REPLICATE)


def side_by_color(frame: np.ndarray, x: int, y: int, w: int = 40, h: int = 11) -> Optional[str]:
    """Бейдж «Open Short» красный, «Open Long» зелёный."""
    px = frame[max(0, y):y + h, max(0, x):x + w].reshape(-1, 3).astype(int)
    px = px[px.max(axis=1) > 90]
    if len(px) < 15:
        return None
    b, g, r = px.mean(axis=0)
    if r > 1.6 * g and r > 70:
        return "short"
    if g > 1.3 * r and g > 70:
        return "long"
    return None


FORM_TTL = 60.0   # форма ордера меняется редко — читаем её не чаще раза в минуту (экономия CPU)

SIZE_VOTE_CONF = 0.8
_THOUSANDS = re.compile(r"[1-9]\d{0,2}(?:[.,]+\d{3})+")


def size_vote_value(text: str, conf: float, panel_size: Optional[float]) -> Optional[float]:
    """Голос вырезки за объём. На Kick запятая тысяч в «50,000» (9 px) в увеличенной вырезке читается точкой —
    «50.000» = 50; два таких голоса перевешивали верное чтение панели (03.12, STRK). Если вырезка — те же цифры
    группами по три, что и объём панели, это голос за панель: разделитель здесь не различить, а неверную
    трактовку (×1000) всё равно отсеет сверка объём × цена / маржа = плечо."""
    if conf < SIZE_VOTE_CONF:
        return None
    v = parse_number(text)
    if panel_size is not None and v != panel_size:
        token = text.strip().split(" ")[0] if text else ""
        if _THOUSANDS.fullmatch(token) and float(re.sub(r"[.,]", "", token)) == panel_size:
            return panel_size
    return v


ALT_MIN_P = 0.01       # вторая гипотеза сети по цифре берётся в перебор, если её вероятность не меньше
ALT_MAX_POS = 6        # позиций с заменами — не больше (вариантов до 2^6)
ALT_MARGIN = 5.0       # самый вероятный сошедшийся вариант должен быть вероятнее другого сошедшегося хотя бы во столько
_DIGITS = frozenset("0123456789")


def ctc_alternatives(P: np.ndarray, chars, min_p: float = ALT_MIN_P, max_pos: int = ALT_MAX_POS) -> list:
    """Варианты строки по выходу CTC-распознавателя (T×C вероятностей, класс 0 — пусто): жадное чтение плюс
    замены цифры на другую цифру там, где сеть дала ей заметную вероятность (03.12: на месте «6» в SL 54 650 —
    «4» 0.937, «6» 0.033). → [(текст, log-вероятность выбранных символов)], самый вероятный первым."""
    am = P.argmax(axis=1)
    pos, prev = [], 0
    for t in range(P.shape[0]):
        c = int(am[t])
        if c != 0 and c != prev:
            ch = chars[c]
            opts = [(ch, float(P[t, c]))]
            if ch in _DIGITS:
                for j in np.argsort(-P[t])[:6]:
                    cj = chars[int(j)]
                    if int(j) != c and cj in _DIGITS and P[t, j] >= min_p:
                        opts.append((cj, float(P[t, j])))
            pos.append(opts)
        prev = c
    alts = sorted((i for i, o in enumerate(pos) if len(o) > 1), key=lambda i: -pos[i][1][1])[:max_pos]
    out = []
    for combo in range(1 << len(alts)):
        pick = {i: 1 for b, i in enumerate(alts) if combo >> b & 1}
        text, logp = "", 0.0
        for i, opts in enumerate(pos):
            ch, p = opts[pick.get(i, 0)] if pick.get(i, 0) < len(opts) else opts[0]
            text += ch
            logp += math.log(max(p, 1e-9))
        out.append((text, logp))
    return sorted(out, key=lambda t: -t[1])


class PanelReader:
    def __init__(self, ocr=None):
        if ocr is None:
            from rapidocr_onnxruntime import RapidOCR
            # по умолчанию детектор растягивает картинку до короткой стороны 736 px — одно чтение на сервере
            # шло ~20 с. 320 даёт ту же точность на эталонных кадрах (0 ошибок) в 2.5 раза быстрее.
            ocr = RapidOCR(det_limit_type="min", det_limit_side_len=320, intra_op_num_threads=1,
                           inter_op_num_threads=1)
        self.ocr = ocr
        self.layout = TWITCH
        self.tpsl = TWITCH.tpsl
        self._form = (None, None)
        self._form_at = 0.0
        self._last_ocr = (None, None)  # (картинка, ответ OCR) последнего ocr_boxes — для разбора вариантов
        self.tpsl_rects = []           # прямоугольник строки TP/SL каждой прочитанной позиции (None — не видна)
        self.tpsl_unread = False

    def form(self, frame, force: bool = False):
        """(монета, плечо) из формы ордера, с кешем на FORM_TTL. На Kick формы с плечом не видно — (None, None),
        и плечо считается из объёма, средней и маржи (Pos.leverage)."""
        L = self.layout
        if L.form_header is None or L.form_lev is None:
            return None, None
        if force or time.time() - self._form_at > FORM_TTL or self._form == (None, None):
            self._form = parse_form(self.ocr_boxes(frame, L.form_header, 2), self.ocr_boxes(frame, L.form_lev, 2))
            self._form_at = time.time()
        return self._form

    def ocr_boxes(self, frame: np.ndarray, rect, scale: int) -> list:
        x, y, w, h = (int(v) for v in rect)
        img = _prep(frame[max(0, y):y + h, max(0, x):x + w], scale)
        res, _ = self.ocr(img, use_cls=False)
        self._last_ocr = (img, res)
        out = []
        for pts, text, conf in res or []:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            out.append(Box((min(xs) - PAD) / scale, (min(ys) - PAD) / scale,
                           (max(xs) - min(xs)) / scale, (max(ys) - min(ys)) / scale, text, float(conf)))
        return out

    def ocr_line(self, frame, rect, scale):
        """Одна строка текста без детектора (в ~50 раз быстрее): (текст, уверенность)."""
        x, y, w, h = (int(v) for v in rect)
        c = cv2.resize(frame[max(0, y):y + h, max(0, x):x + w], None, fx=scale, fy=scale,
                       interpolation=cv2.INTER_CUBIC)
        g = cv2.normalize(c.max(axis=2), None, 0, 255, cv2.NORM_MINMAX)
        res, _ = self.ocr(cv2.cvtColor(255 - g, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False, use_rec=True)
        if not res:
            return "", 0.0
        return str(res[0][0]), float(res[0][1])

    def _size_rect(self, cx, cy, sym_box):
        """Вырезка значения объёма. На Kick рамка карточки у левого края роняла уверенность «0.1000» до 0.77
        (порог голоса 0.8) — вырезка начинается правее неё."""
        L = self.layout
        return (cx + L.size_dx, cy + sym_box.y + L.size_dy, SIZE_W - L.size_dx, SIZE_H)

    def _size_votes(self, frame, rect, panel_size):
        """Дополнительные чтения объёма (×3, ×2, ×4, только распознаватель) — до двух совпадений с панелью."""
        votes = []
        for sc in (3, 2, 4):
            text, conf = self.ocr_line(frame, rect, sc)
            votes.append(size_vote_value(text, conf, panel_size))
            if vote([panel_size] + votes) is not None:
                break
        return votes

    def _read_card(self, frame, cx, cy, boxes, sym_box, symbol, known=None):
        """Одна карточка позиции; (cx, cy) — левый верхний угол вырезки, в которой лежат boxes.
        known — уже подтверждённые позиции: если объём и маржа не изменились, лишние чтения объёма не нужны."""
        form_sym, form_lev = self.form(frame)
        flev = form_lev if form_sym == symbol else None
        side = side_by_color(frame, int(cx + sym_box.x - 2), int(cy + sym_box.y + 11))
        if side is None:
            return None, "сторона не определена"
        quick, _ = parse_card(boxes, sym_box, symbol, None, flev)
        k = (known or {}).get((symbol, side))
        if (quick is not None and k is not None and abs(quick.size - k.size) < 1e-9 and k.margin
                and abs(quick.margin - k.margin) <= k.margin * 0.002):
            pos, why = quick, ""
            self.last_votes = "не нужны: позиция не менялась"
        else:
            panel_size = parse_card(boxes, sym_box, symbol, None, None)[0]
            rect = self._size_rect(cx, cy, sym_box)
            votes = self._size_votes(frame, rect, panel_size.size if panel_size else None)
            self.last_votes = votes
            pos, why = parse_card(boxes, sym_box, symbol, None, flev, votes)
            if pos is None and "плечом" in why:        # вдруг он поменял плечо — перечитать форму сразу
                form_sym, form_lev = self.form(frame, force=True)
                pos, why = parse_card(boxes, sym_box, symbol, None, form_lev if form_sym == symbol else None, votes)
        if pos is None:
            return None, why
        tp = sl = None
        dx, dy, tw, th = self.tpsl
        parsed = self._read_tpsl(frame, (cx + dx, cy + sym_box.y + dy, tw, th), side, pos.mark, pos.avg, pos.size)
        known = parsed is not None
        if known:
            tp, sl = parsed
        self.tpsl_rects.append((cx + dx, cy + sym_box.y + dy, tw, th))
        return Pos(pos.symbol, side, pos.size, pos.avg, pos.margin, pos.mark, tp, sl, known, pos.lev), ""

    def _read_tpsl(self, frame, rect, side, mark, avg=None, size=None):
        """(tp, sl) | None.
        • Строки TP/SL нет, на её месте кнопки «Close Position / Reverse» — у Раста стопов нет: (None, None).
        • Сумма в скобках — (цена − средняя) × объём: если она сошлась с ценой, чтение верное. Не сошлась —
          чтение отбрасывается: 01.12 «60,600.0($189.62)» дважды прочиталось как «60,400», и бот переставлял стоп.
        • Иначе уверенное чтение (conf ≥ 0.75) или два совпавших чтения в разных масштабах (на Kick у верно
          прочитанной строки уверенность 0.71–0.81)."""
        reads, seen = [], False
        x, y, w, h = rect
        for i, (sc, dy) in enumerate(TPSL_TRIES):
            tb = self.ocr_boxes(frame, (x, y + dy, w, h), sc)
            text = " ".join(b.text for b in sorted(tb, key=lambda b: b.x))
            seen = seen or tpsl_text_seen(text)
            if i == 0 and all(r.search(text) for r in _BUTTONS):
                self.last_tpsl = ["строки TP/SL нет"]
                return None, None
            parsed = parse_tpsl(text, mark) or tpsl_lone(text, mark, side, avg, size)
            if parsed is not None and not valid_tpsl(side, mark, *parsed):
                parsed = None
            if parsed is not None:
                verdict = tpsl_verdicts(text, mark, avg, size)
                checks = [verdict.get(v, "unknown") for v in parsed if v is not None]
                if "bad" in checks:
                    # цифра 6 прочитана как 4 (или наоборот): сумма в скобках однозначно даёт верную цену
                    fix = tpsl_fix(text, mark, avg, size)
                    fixed = tuple(fix.get(v, v) if v is not None else None for v in parsed)
                    if fixed != parsed and valid_tpsl(side, mark, *fixed) and all(
                            v is None or v in fix.values() or verdict.get(v) == "ok" for v in fixed):
                        self.last_tpsl = reads + [fixed]
                        return fixed
                    parsed = None
                elif checks and all(c == "ok" for c in checks):
                    self.last_tpsl = reads + [parsed]
                    return parsed
            if parsed is None and tpsl_text_seen(text):
                # цена не сошлась с суммой: вторые гипотезы сети по цифрам — какая-то из них сходится
                alt = self._alt_tpsl(side, mark, avg, size)
                if alt is not None:
                    self.last_tpsl = reads + [("варианты", alt)]
                    return alt
            if i == 0 and parsed is not None and all(b.conf >= 0.75 for b in tb):
                self.last_tpsl = [parsed]
                return parsed
            reads.append(parsed)
            agreed = [r for r in reads if r is not None and reads.count(r) >= 2]
            if agreed:
                self.last_tpsl = reads
                return agreed[0]
        self.last_tpsl = reads
        self.tpsl_unread = self.tpsl_unread or seen     # стопы у Раста есть, но не сошлись — перечитать скоро
        return None

    def _rec_probs(self, img, pts):
        """Выход распознавателя RapidOCR по одному найденному куску: вероятности символов по шагам (T×C)."""
        rec = self.ocr.text_rec
        crop = self.ocr.get_crop_img_list(img, [np.array(pts, np.float32)])[0]
        orig, got = rec.postprocess_op, {}

        class Capture:
            def __call__(self, preds, *a, **kw):
                got["p"] = preds
                return orig(preds, *a, **kw)

            def __getattr__(self, name):
                return getattr(orig, name)
        rec.postprocess_op = Capture()
        try:
            rec([crop])
        finally:
            rec.postprocess_op = orig
        return got["p"][0], orig.character

    def _alt_tpsl(self, side, mark, avg, size):
        """Варианты строки TP/SL из вероятностей сети (ctc_alternatives): берётся самый вероятный вариант, где
        каждая цена сошлась со своей суммой в скобках. Два разных сошедшихся варианта близки по вероятности
        (меньше чем в ALT_MARGIN раз) — не угадываем: None."""
        img, res = self._last_ocr
        if not (avg and size) or img is None or not res or len(res) != 1:
            return None
        try:
            P, chars = self._rec_probs(img, res[0][0])
        except Exception:                       # другой OCR (тесты) или сбой — без вариантов
            return None
        verified = {}
        for text, logp in ctc_alternatives(P, chars):
            parsed = parse_tpsl(text, mark)
            if parsed is None or parsed == (None, None) or not valid_tpsl(side, mark, *parsed):
                continue
            verdict = tpsl_verdicts(text, mark, avg, size)
            checks = [verdict.get(v, "unknown") for v in parsed if v is not None]
            if checks and all(c == "ok" for c in checks):
                verified.setdefault(parsed, logp)
        if not verified:
            return None
        best = sorted(verified.items(), key=lambda kv: -kv[1])
        if len(best) > 1 and best[0][1] - best[1][1] < math.log(ALT_MARGIN):
            return None
        return best[0][0]

    def _read_cut_card(self, frame, cx, cy, boxes, sym_box, symbol, known=None):
        """Карточка, обрезанная снизу (Kick: последняя позиция уходит под нижнее меню приложения). Видны монета,
        сторона, объём и маржа; средней цены и строки TP/SL нет. Без средней нет сверки с плечом, поэтому объём
        принимается только подтверждённым ≥2 чтениями. Средняя и плечо — из уже подтверждённой позиции, если
        объём не менялся; TP/SL — «не прочитаны» (трекер оставит прежние)."""
        side = side_by_color(frame, int(cx + sym_box.x - 2), int(cy + sym_box.y + 11))
        if side is None:
            return None, "сторона не определена"
        quick, why = parse_card_cut(boxes, sym_box, symbol)
        k = (known or {}).get((symbol, side))
        if (quick is not None and k is not None and abs(quick.size - k.size) < 1e-9 and k.margin
                and abs(quick.margin - k.margin) <= k.margin * 0.002):
            pos = quick
            self.last_votes = "не нужны: позиция не менялась"
        else:
            rect = self._size_rect(cx, cy, sym_box)
            votes = self._size_votes(frame, rect, quick.size if quick else None)
            self.last_votes = votes
            pos, why = parse_card_cut(boxes, sym_box, symbol, votes)
            if pos is None:
                return None, why
        same = k is not None and abs(pos.size - k.size) < 1e-9
        self.tpsl_rects.append(None)
        return Pos(symbol, side, pos.size, k.avg if same else None, pos.margin,
                   lev=k.leverage if k is not None else None), ""

    def reread_tpsl(self, frame: np.ndarray, last: Reading) -> Optional[Reading]:
        """Перечитать только непрочитанные строки TP/SL последнего полного чтения (панель с тех пор не менялась —
        прямоугольники строк те же). None — не получится (нет прямоугольников / панели) → нужно полное чтение."""
        rects = list(self.tpsl_rects)
        if last is None or not last.ok or len(rects) != len(last.positions):
            return None
        todo = [i for i, p in enumerate(last.positions) if not p.tpsl_known and rects[i] is not None]
        if not todo:
            return None
        G = geometry(frame)
        if G.panel is None:
            return None
        self.layout, self.scale, self.tpsl = G.layout, G.scale, G.tpsl
        self.tpsl_unread = False
        positions = list(last.positions)
        for i in todo:
            p = positions[i]
            parsed = self._read_tpsl(G.frame, rects[i], p.side, p.mark, p.avg, p.size)
            if parsed is not None:
                positions[i] = replace(p, tp=parsed[0], sl=parsed[1], tpsl_known=True)
        self.tpsl_rects = rects
        return Reading(True, tuple(positions), last.n_tab, None, "", time.time(), tpsl_unread=self.tpsl_unread)

    def read(self, frame: np.ndarray, with_balance: bool = False, known: dict = None) -> Reading:
        now = time.time()
        self.tpsl_rects, self.tpsl_unread = [], False
        G = geometry(frame)
        L, frame = G.layout, G.frame
        self.layout, self.scale, self.tpsl = L, G.scale, G.tpsl
        balance = None
        if with_balance:
            balance = parse_balance(self.ocr_boxes(frame, G.balance, BAL_SCALE))
        if G.panel is None:
            return Reading(False, (), None, balance, "панель позиций не видна", now)
        px0, py0, pw, ph = G.panel
        boxes = self.ocr_boxes(frame, (px0, py0, pw, ph), PANEL_SCALE)
        self.last_boxes = boxes
        n = parse_tab(boxes)
        if n is None:
            return Reading(False, (), None, balance, "вкладка позиций не прочитана", now)
        cards = find_cards(boxes)
        if n == 0:
            if cards:
                return Reading(False, (), n, balance, "вкладка 0, но карточка видна", now)
            return Reading(True, (), 0, balance, "", now)
        if len(cards) != 1:
            return Reading(False, (), n, balance, "карточка позиции не найдена", now)
        sym_box, symbol = cards[0]
        pos, why = self._read_card(frame, px0, py0, boxes, sym_box, symbol, known)
        if pos is None:
            return Reading(False, (), n, balance, why, now)
        positions = [pos]
        prev = py0 + sym_box.y                        # строка монеты предыдущей карточки
        for i in range(1, n):
            top = int(prev + NEXT_FROM)
            hidden = Reading(False, (), n, balance, f"у него {n} позиций, на экране видно только {i}", now)
            if top + 30 > G.bottom:
                return hidden
            cb = self.ocr_boxes(frame, (px0, top, pw, min(NEXT_H, G.bottom - top)), PANEL_SCALE)
            cs = find_cards(cb)
            if len(cs) != 1:
                return Reading(False, (), n, balance, f"карточка позиции №{i + 1} не найдена", now)
            prev = top + cs[0][0].y
            cut = prev + CARD_FULL_H > G.bottom
            if cut and not (L.cut_last and i == n - 1 and prev + CUT_MIN_H <= G.bottom):
                return hidden
            read_card = self._read_cut_card if cut else self._read_card
            p, why = read_card(frame, px0, top, cb, cs[0][0], cs[0][1], known)
            if p is None and not cut and L.cut_last:
                # Kick: нижняя карточка в момент прокрутки панели читается не целиком («нет подписи средней
                # цены») — берём из неё то, что видно, как из обрезанной, а не слепнем по всем позициям сразу
                p, why_cut = self._read_cut_card(frame, px0, top, cb, cs[0][0], cs[0][1], known)
                why = why if p is None else ""
            if p is None:
                return Reading(False, (), n, balance, f"позиция №{i + 1}: {why}", now)
            positions.append(p)
        if len({(p.symbol, p.side) for p in positions}) != len(positions):
            return Reading(False, (), n, balance, "две карточки с одной и той же позицией", now)
        return Reading(True, tuple(positions), n, balance, "", now, tpsl_unread=self.tpsl_unread)


class ChangeDetector:
    """Говорит, изменилась ли панель в зоне статичных полей (PnL и mark замаскированы)."""

    def __init__(self, diff: int = 25, min_pixels: int = 5):
        # на живом стриме шум сжатия — 1–6 одиночных пикселей; считаем только «кластеры» (≥3 изменённых
        # в окне 3×3): шум → 0, смена одной цифры объёма → ~15 px
        self.diff = diff
        self.min_pixels = min_pixels
        self.ref = None

    SIG_H = 360          # вкладки + до трёх карточек

    @staticmethod
    def _sig(frame: np.ndarray) -> np.ndarray:
        G = geometry(frame)
        L, frame = G.layout, G.frame
        if G.panel is None:                               # панели нет: появится — подпись сменит форму
            return np.zeros((1, 1), np.int16)
        x, y, cw = G.panel[0], max(0, G.panel[1]), G.panel[2]
        h = ChangeDetector.SIG_H
        g = np.zeros((h, cw), np.int16)
        bottom = min(y + h, G.bottom)                     # ниже — баланс / меню приложения
        if bottom > y:
            g[:bottom - y] = cv2.cvtColor(frame[y:bottom, x:x + cw], cv2.COLOR_BGR2GRAY).astype(np.int16)
        pnl_x, val_x, tpsl_x = L.mask_x
        for i in range(3):                                # динамичные поля каждой карточки
            o = i * L.card_pitch
            g[max(0, 45 + o):max(0, 80 + o), pnl_x:] = 0     # PnL
            g[max(0, 75 + o):max(0, 140 + o), val_x:] = 0    # маржа/ratio/mark/liq
            g[max(0, 136 + o):max(0, 155 + o), tpsl_x:] = 0  # суммы в скобках у TP/SL
        return g

    def changed(self, frame: np.ndarray) -> bool:
        sig = self._sig(frame)
        if self.ref is None or self.ref.shape != sig.shape:    # первый кадр или сменилась площадка
            return True
        d = (np.abs(sig - self.ref) > self.diff).astype(np.float32)
        clustered = (cv2.boxFilter(d, -1, (3, 3), normalize=False) >= 3) & (d > 0)
        return int(clustered.sum()) >= self.min_pixels

    def remember(self, frame: np.ndarray) -> None:
        self.ref = self._sig(frame)
