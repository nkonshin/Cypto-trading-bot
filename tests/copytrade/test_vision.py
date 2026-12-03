"""Распознавание настоящих кадров стрима (RapidOCR)."""
import os

import cv2
import pytest

pytest.importorskip("rapidocr_onnxruntime")

from copytrade.vision import ChangeDetector, PanelReader, side_by_color  # noqa: E402

FX = os.path.join(os.path.dirname(__file__), "fixtures")


@pytest.fixture(scope="module")
def reader():
    return PanelReader()


@pytest.fixture(autouse=True)
def fresh_kick_scale():
    """Кадр без панели ставит паузу перебора масштабов Kick на 20 с — тесты друг другу не мешают."""
    from copytrade import vision
    vision._KICK_SCALE.update(s=1.38, fail_at=0.0)


@pytest.mark.parametrize("name,mark,balance", [("short_btc_a", 59086.1, 748.7413), ("short_btc_b", 59077.7, 752.9813)])
def test_real_short_btc(reader, name, mark, balance):
    r = reader.read(cv2.imread(os.path.join(FX, name + ".jpg")), with_balance=True)
    assert r.ok, r.reason
    assert r.n_tab == 1
    assert r.balance == balance
    (p,) = r.positions
    assert (p.symbol, p.side, p.size, p.avg) == ("BTCUSDT", "short", 0.2, 59571.7)
    assert p.mark == mark
    assert p.margin == 245.5788 and p.leverage == 50
    assert p.tpsl_known and (p.tp, p.sl) == (54321.0, 59750.0)


def test_panel_shifted_by_limit_order_form(reader):
    """Раст переключил форму на лимитный ордер — панель уехала на 9 px вниз, SL перенесён на 59 600."""
    r = reader.read(cv2.imread(os.path.join(FX, "short_btc_04_limitform.jpg")), with_balance=True)
    assert r.ok, r.reason
    (p,) = r.positions
    assert (p.symbol, p.side, p.size, p.avg, p.leverage) == ("BTCUSDT", "short", 0.4, 59345.0, 50)
    assert p.tpsl_known and (p.tp, p.sl) == (54321.0, 59600.0)
    assert r.balance == 815.6503


GOLDEN = {   # кадр → (сторона, объём, средняя) — что реально было на экране
    "short_btc_a": ("short", 0.2, 59571.7),
    "short_btc_b": ("short", 0.2, 59571.7),
    "short_btc_04_limitform": ("short", 0.4, 59345.0),
    "srv_short_04_zero_glitch": ("short", 0.4, 59345.0),    # на сервере OCR прочитал объём как «04000»
    "srv_short_04_unit_glitch": ("short", 0.4, 59345.0),    # подпись «Poions 0BTC)»
    "srv_short_04_usot_glitch": ("short", 0.4, 59345.0),    # монета «BTCUSOT»
    "srv_short_04_lowconf": ("short", 0.4, 58967.2),        # объём «0.4000» с conf 0.84 — бот слеп 24 мин
    "srv_short_04_read_as_06": ("short", 0.4, 58967.2),     # сервер дважды прочитал «0.6000»
}


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_never_wrong_on_real_frames(reader, name):
    """Главная гарантия: кадр можно не прочитать (бот подождёт следующий), но нельзя прочитать неверно."""
    r = reader.read(cv2.imread(os.path.join(FX, name + ".jpg")))
    if r.ok:
        (p,) = r.positions
        assert (p.side, p.size, p.avg) == GOLDEN[name]
        if p.tpsl_known:
            assert p.tp == 54321.0 and p.sl in (59750.0, 59600.0, 59400.0)


def test_low_confidence_size_now_read(reader):
    r = reader.read(cv2.imread(os.path.join(FX, "srv_short_04_lowconf.jpg")))
    assert r.ok, r.reason


def test_anchor_rejects_ad_frame():
    from copytrade.vision import locate
    ad = cv2.resize(cv2.imread(os.path.join(FX, "ad_break.jpg")), (1720, 720))
    assert locate(ad) is None
    assert PanelReader.read(PanelReader(ocr=lambda img: ([], 0)), ad).reason == "панель позиций не видна"


def test_side_color_on_real_frame():
    f = cv2.imread(os.path.join(FX, "short_btc_a.jpg"))
    assert side_by_color(f, 281, 492) == "short"
    assert side_by_color(f, 540, 490, 85, 12) == "long"    # зелёный PnL — как бейдж Long


def test_change_detector_ignores_pnl_and_mark():
    a = cv2.imread(os.path.join(FX, "short_btc_a.jpg"))
    b = cv2.imread(os.path.join(FX, "short_btc_b.jpg"))
    d = ChangeDetector()
    assert d.changed(a)
    d.remember(a)
    assert not d.changed(b)            # отличаются только PnL, mark и ratio
    c = a.copy()
    c[517:528, 291:297] = a[517:528, 305:311]   # 0.2000 → 0.0000: сменилась одна цифра
    assert d.changed(c)
    n = a.copy()                                # шум сжатия живого стрима: одиночные пиксели
    for y, x in ((457, 300), (457, 330), (457, 352), (484, 318), (484, 340), (530, 400)):
        n[y, x] = 255 - n[y, x]
    assert not d.changed(n)



def test_real_hedge_frame_two_cards(reader):
    """25.11: Раст захеджировался — LONG 0.2 и SHORT 0.2 по BTC; форма короче, панель выше на 152 px."""
    r = reader.read(cv2.imread(os.path.join(FX, "hedge_long02_short02.jpg")), with_balance=True)
    assert r.ok, r.reason
    assert r.n_tab == 2 and r.balance == 925.8127
    pos = {p.side: p for p in r.positions}
    assert (pos["long"].size, pos["long"].avg, pos["long"].leverage) == (0.2, 58669.3, 50)
    assert (pos["short"].size, pos["short"].avg, pos["short"].leverage) == (0.2, 58967.2, 50)
    # у шорта на экране «59,300.0($66.56)», а OCR во всех масштабах читает сумму как «56.56» — цена с суммой не
    # сходится, и стопы считаются непрочитанными (бот оставит прежние), а не принимаются наугад
    assert not pos["short"].tpsl_known or (pos["short"].tp, pos["short"].sl) == (54321.0, 59300.0)
    assert (pos["long"].tp, pos["long"].sl) == (None, 58250.0)


def test_unchanged_position_skips_extra_size_reads(reader):
    f = cv2.imread(os.path.join(FX, "hedge_long02_short02.jpg"))
    first = reader.read(f)
    known = {(p.symbol, p.side): p for p in first.positions}
    again = reader.read(f, known=known)
    assert again.ok and reader.last_votes == "не нужны: позиция не менялась"
    assert {(p.side, p.size) for p in again.positions} == {("long", 0.2), ("short", 0.2)}


# ---------- Kick (с 30.11.2026): сцена 16:9, панель крупнее, вторая карточка уходит под меню приложения ----------

def test_layout_by_frame_shape():
    import numpy as np
    from copytrade.vision import KICK, TWITCH, layout_for
    assert layout_for(np.zeros((720, 1720, 3), np.uint8)) is TWITCH
    assert layout_for(np.zeros((1080, 1920, 3), np.uint8)) is KICK
    assert layout_for(np.zeros((720, 1280, 3), np.uint8)) is KICK          # Kick отдал 720p


def test_kick_frame_reads_full_and_cut_card(reader):
    """30.11, Kick: BTC LONG 0.2 видна целиком; BZUSDT LONG 60 обрезана снизу — средней и TP/SL не видно."""
    r = reader.read(cv2.imread(os.path.join(FX, "kick_btc_long02_bz_cut.jpg")), with_balance=True)
    assert r.ok, r.reason
    assert r.n_tab == 2 and r.balance == 1485.5447
    btc, bz = r.positions
    assert (btc.symbol, btc.side, btc.size, btc.avg, btc.margin, btc.mark, btc.leverage) == \
        ("BTCUSDT", "long", 0.2, 58027.5, 241.4261, 58710.6, 50)
    assert btc.tpsl_known and (btc.tp, btc.sl) == (66666.0, 57100.0)
    assert (bz.symbol, bz.side, bz.size, bz.margin) == ("BZUSDT", "long", 60.0, 212.2194)
    assert bz.avg is None and bz.leverage is None and not bz.tpsl_known
    assert reader.last_votes == [60.0]                   # объём обрезанной карточки подтверждён вторым чтением


def test_kick_cut_card_takes_avg_and_leverage_from_known(reader):
    f = cv2.imread(os.path.join(FX, "kick_btc_long02_bz_cut_b.jpg"))
    from copytrade.model import Pos
    known = {("BZUSDT", "long"): Pos("BZUSDT", "long", 60.0, 91.48, 212.2194, lev=30)}
    r = reader.read(f, known=known)
    assert r.ok, r.reason
    bz = r.positions[1]
    assert (bz.size, bz.avg, bz.leverage, bz.tpsl_known) == (60.0, 91.48, 30, False)
    assert reader.last_votes == "не нужны: позиция не менялась"
    known = {("BZUSDT", "long"): Pos("BZUSDT", "long", 40.0, 91.48, 150.0, lev=30)}    # объём был другой
    bz = reader.read(f, known=known).positions[1]
    assert (bz.size, bz.avg, bz.leverage) == (60.0, None, 30)       # средняя от старого объёма не подходит


def test_kick_change_detector():
    a = cv2.imread(os.path.join(FX, "kick_btc_long02_bz_cut.jpg"))
    b = cv2.imread(os.path.join(FX, "kick_btc_long02_bz_cut_b.jpg"))
    d = ChangeDetector()
    d.remember(a)
    assert not d.changed(b)                      # через 8 минут: другие PnL, mark, ratio и баланс
    c = a.copy()
    c[614:625, 370:376] = a[614:625, 365:371]    # 0.2000 → 0.2200
    assert d.changed(c)
    assert d.changed(cv2.imread(os.path.join(FX, "hedge_long02_short02.jpg")))     # сменилась площадка


@pytest.mark.parametrize("name", ["kick_short02_sl60600_bz_cut", "kick_short02_sl60600_up"])
def test_kick_low_confidence_tpsl_row_read_by_votes(reader, name):
    """30.11: SHORT BTC 0.2, у Раста только SL 60 600. Строка «--/60,600.0($189.62)» читалась верно, но с
    уверенностью 0.71 < 0.75 — стоп считался непрочитанным, и копия осталась без стопа."""
    from copytrade.model import Pos
    known = {("BZUSDT", "long"): Pos("BZUSDT", "long", 60.0, 91.68, 212.2194, lev=25)}
    r = reader.read(cv2.imread(os.path.join(FX, name + ".jpg")), known=known)
    assert r.ok, r.reason
    btc = r.positions[0]
    assert (btc.symbol, btc.side, btc.size, btc.avg) == ("BTCUSDT", "short", 0.2, 59651.9)
    assert btc.tpsl_known and (btc.tp, btc.sl) == (None, 60600.0)


def test_kick_second_card_falls_back_to_cut_read(reader, monkeypatch):
    """30.11 на сервере: при прокрутке панели вторая карточка давала «нет подписи средней цены», и бот слеп по
    всем позициям, включая BTC с открытой копией."""
    from copytrade.model import Pos
    full = reader._read_card

    def flaky(frame, cx, cy, boxes, sym_box, symbol, known=None):
        if symbol == "BZUSDT":
            return None, "нет подписи средней цены"
        return full(frame, cx, cy, boxes, sym_box, symbol, known)
    monkeypatch.setattr(reader, "_read_card", flaky)
    known = {("BZUSDT", "long"): Pos("BZUSDT", "long", 60.0, 91.68, 212.2194, lev=25)}
    r = reader.read(cv2.imread(os.path.join(FX, "kick_short02_sl60600_up.jpg")), known=known)
    assert r.ok, r.reason
    btc, bz = r.positions
    assert (btc.side, btc.size, btc.sl) == ("short", 0.2, 60600.0)
    assert (bz.symbol, bz.size, bz.avg, bz.leverage, bz.tpsl_known) == ("BZUSDT", 60.0, 91.68, 25, False)



def test_kick_zoom_100_no_stops_row(reader):
    """02.12: Раст уменьшил зум BitBase (масштаб панели 1.38 → 1.255), и бот двое суток не видел панель.
    У позиции без стопов строки TP/SL нет совсем — под средней ценой сразу кнопки: это «стопов нет»."""
    from copytrade import vision
    r = reader.read(cv2.imread(os.path.join(FX, "kick126_long01_no_tpsl.jpg")), with_balance=True)
    assert r.ok, r.reason
    assert reader.scale == 1.255 and r.balance == 577.5362
    (p,) = r.positions
    assert (p.symbol, p.side, p.size, p.avg, p.margin) == ("BTCUSDT", "long", 0.1, 52896.6, 96.1792)
    assert p.tpsl_known and (p.tp, p.sl) == (None, None)
    # и обратно: после кадра с другим зумом прежний масштаб находится снова
    r = reader.read(cv2.imread(os.path.join(FX, "kick_btc_long02_bz_cut.jpg")))
    assert r.ok and reader.scale == vision.KICK_ZOOMS[3] and r.positions[0].sl == 57100.0


def test_kick_scale_search_pauses_without_panel():
    import numpy as np
    from copytrade import vision
    blank = np.zeros((1080, 1920, 3), np.uint8)
    assert vision.geometry(blank).panel is None
    t = vision._KICK_SCALE["fail_at"]
    assert t > 0
    vision.geometry(blank)
    assert vision._KICK_SCALE["fail_at"] == t                     # следующие 20 с без полного перебора


def test_kick_size_crop_clear_of_card_border(reader):
    """03.12: вырезка объёма на Kick захватывала рамку карточки — «0.1000» читалось с уверенностью 0.76–0.79
    (порог 0.8), голоса пропадали, и позиция 3 минуты не подтверждалась. Вырезка начинается правее рамки."""
    f = cv2.imread(os.path.join(FX, "kick_short01_tp51501_sl52211.jpg"))
    seen = []
    orig = reader.ocr_line

    def spy(frame, rect, scale):
        t, c = orig(frame, rect, scale)
        seen.append((t, c))
        return t, c
    reader.ocr_line = spy
    try:
        r = reader.read(f, with_balance=True)
    finally:
        reader.ocr_line = orig
    assert r.ok, r.reason
    (p,) = r.positions
    assert (p.symbol, p.side, p.size, p.avg, p.leverage) == ("BTCUSDT", "short", 0.1, 52036.3, 60)
    assert p.tpsl_known and (p.tp, p.sl) == (51501.0, 52211.0)
    assert seen and all(t == "0.1000" and c >= 0.9 for t, c in seen), seen


def test_kick_flat_panel_reads_zero_positions(reader):
    r = reader.read(cv2.imread(os.path.join(FX, "kick_flat_position_o.jpg")))
    assert r.ok, r.reason
    assert r.n_tab == 0 and r.positions == ()


def test_kick_sl_amount_dollar_misread_still_reads_stops(reader):
    r = reader.read(cv2.imread(os.path.join(FX, "kick_short01_sl_dollar_as_3.jpg")))
    assert r.ok, r.reason
    (p,) = r.positions
    assert (p.side, p.size, p.avg) == ("short", 0.1, 52716.7)
    assert p.tpsl_known and (p.tp, p.sl) == (52200.0, 53300.0)


def test_kick_sl_six_read_as_four_corrected_by_amount(reader):
    """03.12: SL Раста 54 650 OCR читал как 54 450 во всех 6 попытках — сумма не сходилась, стопы отбрасывались
    целиком, копия стояла без стопа."""
    r = reader.read(cv2.imread(os.path.join(FX, "kick_short005_sl54650_read_as_54450.jpg")))
    assert r.ok, r.reason
    (p,) = r.positions
    assert (p.side, p.size, p.avg) == ("short", 0.05, 54131.6)
    assert p.tpsl_known and (p.tp, p.sl) == (52950.0, 54650.0)


def test_kick_sl_digit_fixed_by_network_second_guess(reader, monkeypatch):
    """Без правила 4↔6: на месте «6» сеть даёт «4» (0.937) и вторым — «6» (0.033). Перебор вторых гипотез по
    цифрам находит вариант, где обе цены сошлись со своими суммами."""
    from copytrade import vision
    monkeypatch.setattr(vision, "tpsl_fix", lambda *a, **k: {})
    r = reader.read(cv2.imread(os.path.join(FX, "kick_short005_sl54650_read_as_54450.jpg")))
    assert r.ok, r.reason
    (p,) = r.positions
    assert p.tpsl_known and (p.tp, p.sl) == (52950.0, 54650.0)


def _probs(seq, chars):
    """Матрица CTC: на каждый символ — шаг с распределением {символ: p}, между символами — пустой шаг."""
    import numpy as np
    idx = {c: i for i, c in enumerate(chars)}
    rows = []
    for dist in seq:
        row = np.full(len(chars), 1e-6)
        for c, p in dist.items():
            row[idx[c]] = p
        rows.append(row)
        blank = np.full(len(chars), 1e-6)
        blank[0] = 0.99
        rows.append(blank)
    return np.array(rows)


def test_ctc_alternatives_swap_digits_by_probability():
    from copytrade.vision import ctc_alternatives
    chars = ["blank"] + list("0123456789,.()$/")
    P = _probs([{"5": .99}, {"4": .93, "6": .05}, {",": .99}, {"1": .6, "7": .3}], chars)
    alts = ctc_alternatives(P, chars)
    texts = [t for t, _ in alts]
    assert texts[0] == "54,1" and set(texts) == {"54,1", "56,1", "54,7", "56,7"}
    assert texts.index("54,7") < texts.index("56,1")             # 0.3 вероятнее 0.05


def test_two_different_verified_variants_close_in_probability_are_not_guessed(reader, monkeypatch):
    """Сошлись два разных варианта (цена+сумма) с близкой вероятностью — не выбираем наугад."""
    from copytrade import vision
    chars = ["blank"] + list("0123456789,.()$/")
    # «54,450.0($15.92)» и «54,650.0($25.92)» — оба сходятся при SHORT 0.05 по 54 131.6
    seq = [{c: .99} for c in "52,950.0($59.08)/54,"] + [{"4": .5, "6": .45}] + [{c: .99} for c in "50.0($"] + \
          [{"1": .5, "2": .45}] + [{c: .99} for c in "5.92)"]
    P = _probs(seq, chars)
    monkeypatch.setattr(reader, "_rec_probs", lambda img, pts: (P, chars))
    reader._last_ocr = ("img", [([[0, 0]] * 4, "x", 0.9)])
    assert reader._alt_tpsl("short", 54280.8, 54131.6, 0.05) is None
    seq[20] = {"4": .9, "6": .02}                                 # «6» сильно менее вероятна — берём «4»+«1»
    P = _probs(seq, chars)
    monkeypatch.setattr(reader, "_rec_probs", lambda img, pts: (P, chars))
    assert reader._alt_tpsl("short", 54280.8, 54131.6, 0.05) == (52950.0, 54450.0)


@pytest.mark.parametrize("name,avg,margin,sl", [("kick_strk_short50000_size_comma_as_dot", 0.04286, 108.5257, 0.044),
                                                ("kick_strk_short50000_size_comma_as_dot_b", 0.03956, 100.0436, None)])
def test_kick_thousands_comma_read_as_dot_in_size_votes(reader, name, avg, margin, sl):
    """03.12: панель читает «50,000», а обе вырезки голосования — «50.000» (запятая на 9 px похожа на точку):
    два голоса за 50 перевешивали, сверка с маржой отбрасывала позицию — шорты STRK на 0.04286 (+$147 у Раста)
    и 0.03956 бот видел, но 75 с и 3.5 мин не мог подтвердить."""
    r = reader.read(cv2.imread(os.path.join(FX, name + ".jpg")))
    assert r.ok, r.reason
    (p,) = r.positions
    assert (p.symbol, p.side, p.size, p.avg, p.margin, p.leverage) == ("STRKUSDT", "short", 50000.0, avg, margin, 20)
    assert p.tpsl_known and p.sl == sl          # во втором кадре стопов ещё нет — строки TP/SL нет


def test_size_vote_thousands_group_counts_for_panel_value_only():
    from copytrade.vision import size_vote_value
    assert size_vote_value("50.000", 0.9, 50000.0) == 50000.0       # запятая → точка
    assert size_vote_value("50,.000", 0.83, 50000.0) == 50000.0     # лишний знак между группами
    assert size_vote_value("50.000", 0.9, None) == 50.0             # панель не прочитана — как есть
    assert size_vote_value("50.000", 0.9, 50.0) == 50.0
    assert size_vote_value("0.100", 0.9, 0.1) == 0.1                # дробный объём — разделитель значим
    assert size_vote_value("0.100", 0.9, 100.0) == 0.1                # «0,100» — не запись тысяч
    assert size_vote_value("5.000", 0.9, 50000.0) == 5.0            # другие цифры — голос не за панель
    assert size_vote_value("50.000", 0.7, 50000.0) is None          # низкая уверенность


def test_reread_only_the_tpsl_row_of_last_reading(reader):
    """Перечитывание одной строки TP/SL по прямоугольнику из последнего полного чтения даёт те же стопы."""
    from dataclasses import replace
    f = cv2.imread(os.path.join(FX, "kick_short005_sl54650_read_as_54450.jpg"))
    full = reader.read(f)
    assert full.ok and len(reader.tpsl_rects) == 1
    last = replace(full, positions=tuple(replace(p, tp=None, sl=None, tpsl_known=False) for p in full.positions),
                   tpsl_unread=True)
    rr = reader.reread_tpsl(f, last)
    assert rr.ok and rr.positions[0].sl == 54650.0 and rr.positions[0].tp == 52950.0 and rr.balance is None
    assert reader.reread_tpsl(f, full) is None                   # перечитывать нечего — нужно полное чтение
