from copytrade.model import Box, Pos
from copytrade.parse import (find_cards, parse_balance, parse_card, parse_card_cut, parse_form, parse_number,
                             parse_tab, parse_tpsl, tpsl_fix, tpsl_lone, tpsl_verdicts, valid_tpsl)


def B(x, y, text, conf=0.99):
    return Box(x, y, 40, 9, text, conf)


def test_parse_number_strict():
    assert parse_number("59,571.7") == 59571.7
    assert parse_number("0.2000") == 0.2
    assert parse_number("245.5788 ®") == 245.5788
    assert parse_number("+97.1200(40.75%)") == 97.12
    assert parse_number("54,3210") is None          # потерянная точка — не угадываем
    assert parse_number("04000") is None            # реальный сбой OCR: «0.4000» → «04000» с conf 0.99
    assert parse_number("5,9571.7") is None
    assert parse_number("abc") is None
    assert parse_number("") is None


def test_parse_tpsl():
    assert parse_tpsl("54,321.0($1,050.14)/59,750.0($35.66)>") == (54321.0, 59750.0)
    assert parse_tpsl("54,321.0($1,050.14)59,750.0($35.66)>") == (54321.0, 59750.0)   # без слеша
    assert parse_tpsl("54,321.0 （$1,050.14) / 59,750.0 ($35.66)") == (54321.0, 59750.0)
    assert parse_tpsl("--/--") == (None, None)
    assert parse_tpsl("54,321.0($1,050.14)/--") == (54321.0, None)
    assert parse_tpsl("54,3210($1.050.14)/59") is None
    assert parse_tpsl("All Positions") is None


def test_parse_tpsl_ocr_glitches_resolved_by_market_price():
    # реальный сбой OCR: «)/» → «V», запятая тысяч → точка
    glitch = "54,321.0($2,009.6V59.600.0($102)"
    assert parse_tpsl(glitch) is None                         # без цены рынка не угадываем
    assert parse_tpsl(glitch, mark=58981.0) == (54321.0, 59600.0)
    assert parse_tpsl("54.321.0($2.009.6)/59.600.0($102)", mark=58981.0) == (54321.0, 59600.0)
    assert parse_tpsl("54,321.0($2,009.6V59.6000($102))", mark=58934.1) == (54321.0, 59600.0)  # сбой на сервере
    assert parse_tpsl("5.432.10($2,009.6)/59,600.0($102)", mark=58981.0) == (54321.0, 59600.0)
    assert parse_tpsl("9($2,009.6)/59,600.0($102)", mark=58981.0) is None
    assert parse_tpsl("--/58,250.0(583.86）>", mark=58712.9) == (None, 58250.0)    # «$» прочитан как «5»
    assert parse_tpsl("-/58,250.0(583.86)>", mark=58712.9) == (None, 58250.0)      # «--» прочитан как «-»


def test_valid_tpsl_respects_side_and_mark():
    assert valid_tpsl("short", 59086.1, 54321.0, 59750.0)
    assert not valid_tpsl("short", 59086.1, 59750.0, 54321.0)     # перепутаны местами
    assert valid_tpsl("long", 59086.1, 62000.0, 57000.0)
    assert not valid_tpsl("long", 59086.1, 5432.0, 57000.0)       # вне ±50% от рынка
    assert not valid_tpsl("short", None, 54321.0, 59750.0)


def test_parse_tab_variants():
    assert parse_tab([B(6, 4, "Posiltion (1)Open Orders（1)Order History")]) == 1
    assert parse_tab([B(6, 4, "Position(0)Open Orders(0)Order History")]) == 0
    assert parse_tab([B(6, 4, "Pesition (2)")]) == 2
    assert parse_tab([B(6, 60, "Position (1)")]) is None              # не в строке вкладок
    assert parse_tab([B(6, 4, "Order History")]) is None


CARD = [
    B(7, 53, "BTCUSDTPerpetual>"),
    B(7, 83, "Pesions (BTC)", 0.91), B(119, 84, "Margin (USDT)"), B(299, 84, "Margin Ratio"),
    B(6, 94, "0.2000", 1.0), B(119, 94, "245.5788", 0.99), B(312, 94, "13.91%"),
    B(6, 110, "Average PositionPrice"), B(118, 110, "MarkPrice"),
    B(6, 121, "59,571.7"), B(118, 120, "59,086.1", 0.98), B(307, 121, "60,524.8"),
]


def test_parse_card_ok():
    (sym_box, sym), = find_cards(CARD)
    p, why = parse_card(CARD, sym_box, sym)
    assert why == ""
    assert (p.symbol, p.size, p.avg, p.margin, p.mark) == ("BTCUSDT", 0.2, 59571.7, 245.5788, 59086.1)
    assert p.leverage == 50


def test_parse_card_garbled_unit_label_still_ok():
    for label in ("Poions 0BTC)", "Posiions (BTC3", "Posions (BTC)"):
        boxes = [b if "BTC)" not in b.text else b._replace(text=label, conf=0.72) for b in CARD]
        (sym_box, sym), = find_cards(boxes)
        p, why = parse_card(boxes, sym_box, sym)
        assert why == "" and p.size == 0.2, label


def test_parse_card_rejects_size_inconsistent_with_margin():
    boxes = [b if b.text != "0.2000" else b._replace(text="04000") for b in CARD]
    (sym_box, sym), = find_cards(boxes)
    assert parse_card(boxes, sym_box, sym)[0] is None
    boxes = [b if b.text != "0.2000" else b._replace(text="2.0000") for b in CARD]   # 10× — плечо 485x
    (sym_box, sym), = find_cards(boxes)
    p, why = parse_card(boxes, sym_box, sym)
    assert p is None and "не сходятся" in why


def test_parse_card_requires_margin():
    boxes = [b for b in CARD if b.text != "245.5788"]
    (sym_box, sym), = find_cards(boxes)
    p, why = parse_card(boxes, sym_box, sym)
    assert p is None and "маржа" in why


def test_parse_card_rejects_low_confidence_size():
    boxes = [b if b.text != "0.2000" else b._replace(conf=0.7) for b in CARD]
    (sym_box, sym), = find_cards(boxes)
    p, why = parse_card(boxes, sym_box, sym)
    assert p is None and "объём" in why


def test_parse_card_rejects_contract_units_and_bad_symbol():
    boxes = [b if "BTC)" not in b.text else b._replace(text="Positions (Cont)") for b in CARD]   # контракты
    (sym_box, sym), = find_cards(boxes)
    assert parse_card(boxes, sym_box, sym)[0] is None
    boxes = [b if "Perpetual" not in b.text else b._replace(text="BTCU5DTPerpetual>") for b in CARD]
    (sym_box, sym), = find_cards(boxes)
    p, why = parse_card(boxes, sym_box, sym)
    assert p is None and "монета" in why


def test_usdt_suffix_ocr_glitch_fixed():
    for text in ("BTCUSOTPerpetual>", "BTCUSD7Perpetual", "ETHUS0TPerpetual >"):
        (_, sym), = find_cards([B(7, 53, text)])
        assert sym.endswith("USDT"), text


def test_leverage_without_margin_is_unknown():
    assert Pos("BTCUSDT", "short", 0.2, 59571.7).leverage is None
    assert Pos("BTCUSDT", "short", 0.2, 59571.7, margin=1191.4).leverage == 10


def test_parse_balance():
    assert parse_balance([B(2, 6, "AssetsVahue", 0.93), B(2, 26, "748.7413USDT-", 0.95), B(90, 26, "$748.74")]) == 748.7413
    assert parse_balance([B(2, 26, "748.7413USDT-", 0.6)]) is None



def test_form_leverage_catches_digit_substitution():
    """0.4 → 0.6 даёт 73x — близко к стандартным 75x, но плечо в форме 50x: чтение отбрасывается."""
    card = [B(7, 53, "BTCUSDTPerpetual>"), B(7, 83, "Posons (BTC)", 0.74), B(6, 94, "0.6000", 0.95),
            B(120, 94, "486.1696"), B(7, 110, "Average PositionPrice"), B(7, 121, "58,967.2"), B(120, 121, "58,666.1")]
    (sb, sym), = find_cards(card)
    assert parse_card(card, sb, sym)[0] is not None                     # без плеча формы прошло бы как 75x
    p, why = parse_card(card, sb, sym, form_lev=50)
    assert p is None and "50x" in why
    ok = [b if b.text != "0.6000" else b._replace(text="0.4000") for b in card]
    p, _ = parse_card(ok, sb, sym, form_lev=50)
    assert p.size == 0.4 and p.leverage == 50


def test_two_size_reads_must_agree():
    (sb, sym), = find_cards(CARD)
    p, why = parse_card(CARD, sb, sym, size_x4=0.3)
    assert p is None and "по-разному" in why
    assert parse_card(CARD, sb, sym, size_x4=0.2)[0].size == 0.2


def test_parse_form():
    assert parse_form([B(0, 0, "BTCUSDTPerpetual")], [B(0, 0, "lsolated", 0.96), B(90, 0, "50X", 0.92)]) == ("BTCUSDT", 50)
    assert parse_form([B(0, 0, "ETHUSOT Perpetual")], [B(90, 0, "20X", 0.6)]) == ("ETHUSDT", None)



def test_vote():
    from copytrade.parse import vote
    assert vote([0.4, 0.4, None, 0.6]) == 0.4
    assert vote([0.6, 0.4, None, None]) is None          # 1:1 — не решаем
    assert vote([0.4, None, None, None]) is None         # одного чтения мало
    assert vote([0.6, 0.6, 0.4, 0.4]) is None            # ничья


def test_parse_card_with_votes_overrules_panel_misread():
    card = [b if b.text != "0.2000" else b._replace(text="0.6000") for b in CARD]   # панель ошиблась
    (sb, sym), = find_cards(card)
    p, why = parse_card(card, sb, sym, form_lev=50, size_votes=[0.2, 0.2, None])
    assert why == "" and p.size == 0.2
    p, why = parse_card(card, sb, sym, form_lev=50, size_votes=[None, 0.6, None])     # две ошибки совпали
    assert p is None                                                                  # но плечо формы ловит


def test_cut_card_needs_two_matching_size_reads():
    """Обрезанная карточка: средней нет, сверки с плечом нет — объём только подтверждённым двумя чтениями."""
    sym = B(15, 51, "BZUSDT Perpetual>")
    boxes = [sym, B(15, 81, "Positions (BZ)"), B(100, 81, "Margin (USDT)"), B(15, 91, "60.0"), B(100, 91, "212.2194")]
    pos, why = parse_card_cut(boxes, sym, "BZUSDT")
    assert (pos.size, pos.margin, pos.avg) == (60.0, 212.2194, None) and why == ""
    assert parse_card_cut(boxes, sym, "BZUSDT", [None, None, None]) == (None, "объём не подтверждён двумя чтениями ([60.0, None, None, None])")
    assert parse_card_cut(boxes, sym, "BZUSDT", [None, 60.0])[0].size == 60.0
    assert parse_card_cut(boxes, sym, "BZUSDT", [80.0, 80.0])[0].size == 80.0       # два новых чтения перевесили
    assert parse_card_cut(boxes[:-1], sym, "BZUSDT", [60.0]) == (None, "маржа не прочитана")



def test_tpsl_amount_checks_price():
    """Сумма в скобках = |цена − средняя| × объём. 01.12: «60,600.0($189.62)» дважды прочиталось как 60 400,
    и бот переставил стоп Раста, которого тот не двигал. С проверкой суммы такое чтение отбрасывается."""
    short = dict(mark=59634.6, avg=59651.9, size=0.2)
    assert tpsl_verdicts("--/60,600.0($189.62)>", **short) == {60600.0: "ok"}
    assert tpsl_verdicts("--/60,400.0($189.62)>", **short) == {60400.0: "bad"}
    assert tpsl_verdicts("43,210.0($3,288.38)/60,600.0(5189.62)", **short) == {43210.0: "ok", 60600.0: "ok"}
    assert tpsl_verdicts("--/60,600.0(189.62)", mark=59634.6, avg=None, size=None) == {60600.0: "unknown"}
    long_ = dict(mark=58710.6, avg=58027.5, size=0.2)
    assert tpsl_verdicts("66,666.0($1,727.7)/57,100.0($185.5)>", **long_) == {66666.0: "ok", 57100.0: "ok"}


def test_tpsl_lost_dashes():
    assert parse_tpsl("/60.600.0($189.62))", 59634.6) == (None, 60600.0)          # «--» потерялось
    assert parse_tpsl("54,321.0($929.24)/>", 59000.0) == (54321.0, None)
    assert parse_tpsl("x/60,600.0($189.62)", 59634.6) is None
    # «--/» потерялось целиком: одна цена, сошлась с суммой → TP или SL по стороне от рынка
    assert tpsl_lone("60.600.0($18982)>", 59634.6, "short", 59651.9, 0.2) == (None, 60600.0)
    assert tpsl_lone("43,210.0($3,288.38)", 59634.6, "short", 59651.9, 0.2) == (43210.0, None)
    assert tpsl_lone("50.6000($189.52)", 59634.6, "short", 59651.9, 0.2) is None       # сумма не сошлась
    assert tpsl_lone("60.600.0($189.62)/9", 59634.6, "short", 59651.9, 0.2) is None    # рядом ещё цифры


def test_parse_tab_zero_read_as_letter_o():
    """03.12, Kick: у Раста нет позиций, «Position (0)» читается «Position(o)» — бот слеп и не видит закрытия."""
    assert parse_tab([B(15, 4, "Position(o)Open Orders（0)")]) == 0
    assert parse_tab([B(15, 4, "Position (O)")]) == 0


def test_tpsl_dollar_read_as_3_or_8_still_checks_out():
    """03.12, Kick: SL SHORT 0.1 по 52 716.7 — «53,300.0($58.33)» читается «53,300.0(358.33)» / «53300.0(858.33)».
    Сумма без лишнего знака сходится с ценой (583.3 × 0.1 = 58.33) — чтение верное, не отбрасывать."""
    for text in ("52,200.0($51.67)/53,300.0(358.33）", "52,200.0($51.67)/53300.0(858.33）>"):
        assert parse_tpsl(text, 53189.9) == (52200.0, 53300.0), text
        assert tpsl_verdicts(text, 53189.9, 52716.7, 0.1) == {52200.0: "ok", 53300.0: "ok"}, text
    # та же строка, но SL прочитан неверно (53,800) — сумма не сходится
    assert tpsl_verdicts("52,200.0($51.67)/53,800.0(358.33)", 53189.9, 52716.7, 0.1)[53800.0] == "bad"


def test_tpsl_fix_four_six_confusion_by_amount():
    """OCR путает 6 и 4 в цене: 03.12 SL «54,650.0($25.92)» читался «54,450.0($25.92)» (SHORT 0.05 по 54 131.6),
    01.12 «60,600.0($189.62)» — «60,400.0» (SHORT 0.2 по 59 651.9). Сумма в скобках однозначно даёт верную цену."""
    assert tpsl_fix("52,950.0($59.08)/54,450.0($25.92))", 54280.8, 54131.6, 0.05) == {54450.0: 54650.0}
    assert tpsl_fix("--/60,400.0($189.62)", 59086.1, 59651.9, 0.2) == {60400.0: 60600.0}
    assert tpsl_fix("52,950.0($59.08)/54,650.0($25.92)", 54280.8, 54131.6, 0.05) == {}          # всё сходится
    assert tpsl_fix("52,950.0($59.08)/54,350.0($25.92)", 54280.8, 54131.6, 0.05) == {}          # 3≠6 — не угадываем
    assert tpsl_fix("52,950.0($59.08)/54,450.0($99.99)", 54280.8, 54131.6, 0.05) == {}          # сумма не даёт цену
