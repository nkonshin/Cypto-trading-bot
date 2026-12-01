"""Распознавание кадра стрима: вырезки → RapidOCR → разбор → Reading. Плюс детектор изменений панели."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Optional

import cv2
import numpy as np

from copytrade.model import Box, Pos, Reading
from copytrade.parse import (find_cards, parse_balance, parse_card, parse_card_cut, parse_form, parse_number,
                             parse_tab, parse_tpsl, valid_tpsl, vote)

CARD_CHUNK_H = 90                            # вырезка следующей карточки: строка монеты … ряд средней цены
CUT_MIN_H = 64                               # обрезанная карточка: видно хотя бы строку объёма и маржи
ANCHOR_MIN_SCORE = 0.8
SIZE_DX, SIZE_W, SIZE_H = 0, 70, 16          # вырезка значения объёма: от левого края панели; dy — в Layout
PANEL_SCALE, TPSL_SCALE, BAL_SCALE = 2, 4, 3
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


# Twitch (до 30.11.2026): ультраширокая сцена 1720×720, эталон — кадр short_btc_a.
TWITCH = Layout("twitch", (1720, 720), "tabs_anchor.png", (395, 431), (250, 60, 410, 600), (275, 428, 350, 140),
                625, 149, (275, 622, 200, 50), (280, 95, 120, 16), (420, 145, 200, 25), (165, 84, 185, 18),
                (240, 110, 260), False, 38)
# Kick (с 30.11.2026): сцена 16:9, панель BitBase в 1.38 раза крупнее и уже. Кадр 1920×1080 сжимается до
# 1391×783 — шрифт и вертикальные отступы совпадают с Twitch. Левый край панели взят на 130 px левее якоря,
# чтобы колонки легли в те же диапазоны x, что и на Twitch (маржа ≈ 97, правая колонка ≥ 212).
# Вторая карточка уходит под нижнее меню приложения (Home/Markets/Trade) — читается обрезанной.
KICK = Layout("kick", (1391, 783), "tabs_anchor_kick.png", (373, 353), (235, 30, 300, 610), (243, 350, 265, 140),
              626, 149, (15, 680, 250, 50), None, None, (66, 84, 196, 18), (170, 90, 160), True, 40)
_TEMPLATES = {}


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
        self._form = (None, None)
        self._form_at = 0.0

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
        res, _ = self.ocr(_prep(frame[max(0, y):y + h, max(0, x):x + w], scale), use_cls=False)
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

    def _size_votes(self, frame, rect, panel_size):
        """Дополнительные чтения объёма (×3, ×2, ×4, только распознаватель) — до двух совпадений с панелью."""
        votes = []
        for sc in (3, 2, 4):
            text, conf = self.ocr_line(frame, rect, sc)
            votes.append(parse_number(text) if conf >= 0.8 else None)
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
            rect = (cx + SIZE_DX, cy + sym_box.y + self.layout.size_dy, SIZE_W, SIZE_H)
            votes = self._size_votes(frame, rect, panel_size.size if panel_size else None)
            self.last_votes = votes
            pos, why = parse_card(boxes, sym_box, symbol, None, flev, votes)
            if pos is None and "плечом" in why:        # вдруг он поменял плечо — перечитать форму сразу
                form_sym, form_lev = self.form(frame, force=True)
                pos, why = parse_card(boxes, sym_box, symbol, None, form_lev if form_sym == symbol else None, votes)
        if pos is None:
            return None, why
        tp = sl = None
        dx, dy, tw, th = self.layout.tpsl
        parsed = self._read_tpsl(frame, (cx + dx, cy + sym_box.y + dy, tw, th), side, pos.mark)
        known = parsed is not None
        if known:
            tp, sl = parsed
        return Pos(pos.symbol, side, pos.size, pos.avg, pos.margin, pos.mark, tp, sl, known, pos.lev), ""

    def _read_tpsl(self, frame, rect, side, mark):
        """(tp, sl) | None. Уверенное чтение (conf ≥ 0.75) принимается сразу. Иначе строка перечитывается в двух
        других масштабах и принимается значение, совпавшее в двух чтениях: на Kick у верно прочитанной строки
        «--/60,600.0($189.62)» уверенность 0.71–0.81, и стоп Раста по шорту 30.11 не прочитался ни разу."""
        reads = []
        for sc in (TPSL_SCALE, 3, 5):
            tb = self.ocr_boxes(frame, rect, sc)
            parsed = parse_tpsl(" ".join(b.text for b in sorted(tb, key=lambda b: b.x)), mark)
            if parsed is not None and not valid_tpsl(side, mark, *parsed):
                parsed = None
            if sc == TPSL_SCALE and parsed is not None and all(b.conf >= 0.75 for b in tb):
                self.last_tpsl = [parsed]
                return parsed
            reads.append(parsed)
            agreed = [r for r in reads if r is not None and reads.count(r) >= 2]
            if agreed:
                self.last_tpsl = reads
                return agreed[0]
        self.last_tpsl = reads
        return None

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
            rect = (cx + SIZE_DX, cy + sym_box.y + self.layout.size_dy, SIZE_W, SIZE_H)
            votes = self._size_votes(frame, rect, quick.size if quick else None)
            self.last_votes = votes
            pos, why = parse_card_cut(boxes, sym_box, symbol, votes)
            if pos is None:
                return None, why
        same = k is not None and abs(pos.size - k.size) < 1e-9
        return Pos(symbol, side, pos.size, k.avg if same else None, pos.margin,
                   lev=k.leverage if k is not None else None), ""

    def read(self, frame: np.ndarray, with_balance: bool = False, known: dict = None) -> Reading:
        now = time.time()
        L = self.layout = layout_for(frame)
        frame = to_ref(frame, L)
        balance = None
        if with_balance:
            balance = parse_balance(self.ocr_boxes(frame, L.balance, BAL_SCALE))
        off = locate(frame, L)
        if off is None:
            return Reading(False, (), None, balance, "панель позиций не видна", now)
        px0, py0 = L.panel[0] + off[0], L.panel[1] + off[1]
        pw = L.panel[2]
        boxes = self.ocr_boxes(frame, (px0, py0, pw, L.panel[3]), PANEL_SCALE)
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
        for i in range(1, n):
            top = int(py0 + sym_box.y + i * L.card_pitch - 8)
            cut = top + CARD_CHUNK_H > L.panel_bottom
            if cut and not (L.cut_last and i == n - 1 and L.panel_bottom - top >= CUT_MIN_H):
                return Reading(False, (), n, balance, f"у него {n} позиций, на экране видно только {i}", now)
            cb = self.ocr_boxes(frame, (px0, top, pw, L.panel_bottom - top if cut else CARD_CHUNK_H), PANEL_SCALE)
            cs = find_cards(cb)
            if len(cs) != 1:
                return Reading(False, (), n, balance, f"карточка позиции №{i + 1} не найдена", now)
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
        return Reading(True, tuple(positions), n, balance, "", now)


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
        L = layout_for(frame)
        frame = to_ref(frame, L)
        dx, dy = locate(frame, L) or (0, 0)
        x, y, cw = L.panel[0] + dx, max(0, L.panel[1] + dy), L.panel[2]
        h = ChangeDetector.SIG_H
        g = np.zeros((h, cw), np.int16)
        bottom = min(y + h, L.panel_bottom)               # ниже — баланс / меню приложения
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
