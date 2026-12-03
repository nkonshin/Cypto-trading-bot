"""Обработка кадров при 5 кадр/с: свежий кадр без очереди, подтверждение неизменной панелью, баланс не на каждое чтение."""
import asyncio

import pytest

from copytrade import shared
from copytrade.exchange import MarketInfo, PaperAdapter
from copytrade.model import Pos, Reading
from copytrade.tracker import Tracker

BTC = "BTC/USDT:USDT"
P1 = Pos("BTCUSDT", "short", 0.1, 52036.3, 86.7, 52047.9, 51501.0, 52211.0, True)


class FakeTG:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(getattr(msg, "text", msg))


class FakeReader:
    """Отдаёт заранее заданные чтения по очереди; помнит, сколько раз читали и с балансом ли."""

    def __init__(self, *readings):
        self.readings = list(readings)
        self.calls = []

    def read(self, frame, with_balance=False, known=None):
        self.calls.append((frame, with_balance))
        r = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        return Reading(r.ok, r.positions, r.n_tab, 458.48 if with_balance else None, r.reason, 0.0,
                       tpsl_unread=r.tpsl_unread)


class FakeDetector:
    """changed(frame) — кадр с именем, начинающимся на «new», считается изменённым относительно запомненного."""

    def __init__(self):
        self.ref = None

    def changed(self, frame):
        return self.ref is None or frame != self.ref

    def remember(self, frame):
        self.ref = frame


@pytest.fixture
def make_app(tmp_path, monkeypatch):
    monkeypatch.setattr(shared, "DATA_DIR", str(tmp_path))
    from copytrade import main as m

    def fake_paper(equity=200.0, hedged=False):
        return PaperAdapter(markets={BTC: MarketInfo(BTC, 0.0001, 0.0001)}, price_fn=lambda s: 52000.0, equity=equity)
    monkeypatch.setattr(m, "PaperAdapter", fake_paper)
    monkeypatch.setattr(m.App, "save_frame", lambda self, tag: None)

    def make(*readings):
        a = m.App(source=object(), reader=FakeReader(*readings), notifier=FakeTG())
        a.detector = FakeDetector()
        a.tracker = Tracker(confirm_n=2)
        asyncio.run(a.set_mode("notify"))
        return a
    return make


def feed(app, frames):
    async def go():
        for frame, t in frames:
            await app.on_frame(frame, None, now=t)
    asyncio.run(go())


def test_unchanged_panel_confirms_without_second_ocr(make_app):
    """Прочитали кадр, через 0.4 с+ панель та же — это и есть подтверждение: второе распознавание (1.5–3 с) не нужно."""
    app = make_app(Reading(True, (P1,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.2), ("a", 1000.5)])
    assert len(app.reader.calls) == 1
    assert app.tracker.confirmed is not None and app.tracker.confirmed[("BTCUSDT", "short")].sl == 52211.0
    assert any("Вижу панель Раста" in t for t in app.tg.sent)


def test_change_is_read_at_once_and_confirmed_by_next_stable_frame(make_app):
    p2 = Pos("BTCUSDT", "short", 0.2, 52036.3, 173.4, 52047.9, 51501.0, 52211.0, True)
    app = make_app(Reading(True, (P1,), 1), Reading(True, (p2,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])                    # базовая линия
    feed(app, [("new", 1001.0), ("new", 1001.2), ("new", 1001.5)])
    assert len(app.reader.calls) == 2                            # одно чтение на изменение
    assert app.tracker.confirmed[("BTCUSDT", "short")].size == 0.2


def test_changed_again_before_confirmation_reads_again(make_app):
    """Переходный кадр (анимация): следующий кадр уже другой — читаем его, подтверждения по старому нет."""
    app = make_app(Reading(True, (P1,), 1))
    feed(app, [("a", 1000.0), ("b", 1000.5), ("b", 1001.0)])
    assert len(app.reader.calls) == 2


def test_blind_start_does_not_read_every_frame(make_app):
    """Панели нет — не крутим распознавание на каждом из 5 кадров в секунду."""
    app = make_app(Reading(False, (), None, None, "панель позиций не видна"))
    feed(app, [("a", 1000.0 + i * 0.2) for i in range(25)])      # 5 с одного и того же кадра
    assert len(app.reader.calls) <= 3


def test_balance_read_only_when_stale(make_app):
    """Баланс («Assets Value», +0.25 с) — не в каждом чтении, а раз в минуту: к моменту сделки он и так свежий."""
    p2 = Pos("BTCUSDT", "short", 0.2, 52036.3, 173.4, 52047.9, 51501.0, 52211.0, True)
    app = make_app(Reading(True, (P1,), 1), Reading(True, (p2,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])
    app.last_balance = 1000.0
    feed(app, [("new", 1010.0)])
    assert app.reader.calls[0][1] is True and app.reader.calls[1][1] is False


def test_latest_frame_wins_while_busy(make_app):
    """Пока идёт чтение, кадры не копятся в очередь: следующим читается самый свежий."""
    from copytrade import main as m
    app = make_app(Reading(True, (P1,), 1))

    class Src:
        async def frames(self):
            for f in ("f1", "f2", "f3", "f4"):
                yield f
                await asyncio.sleep(0.01)
    seen = []

    async def slow_on_frame(frame, loop=None, now=None):
        seen.append(frame)
        await asyncio.sleep(0.05)
    app.source = Src()
    app.on_frame = slow_on_frame

    async def go():
        task = asyncio.create_task(app.vision_loop())
        await app.frames_loop()
        await asyncio.sleep(0.12)
        task.cancel()
    asyncio.run(go())
    assert seen[0] == "f1" and seen[-1] == "f4" and len(seen) < 4


def test_unknown_stops_are_reread_soon_not_in_a_minute(make_app):
    """03.12: при первом чтении TP/SL не прочитался — бот узнал SL Раста только на плановой проверке через 60 с.
    После события, пока TP/SL позиции неизвестны, перечитываем раз в 2 с (в течение 30 с)."""
    no_stops = Pos("BTCUSDT", "short", 0.1, 52716.7, 91.1, 53189.9)
    with_stops = Pos("BTCUSDT", "short", 0.1, 52716.7, 91.1, 53189.9, 52200.0, 53300.0, True)
    app = make_app(Reading(True, (no_stops,), 1), Reading(True, (with_stops,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])                    # базовая линия без стопов
    feed(app, [("a", 1001.0), ("a", 1002.0), ("a", 1002.6), ("a", 1003.2)])
    assert len(app.reader.calls) == 2                            # перечитали через ~2 с
    assert app.tracker.confirmed[("BTCUSDT", "short")].sl == 53300.0


def test_stop_rereads_end_after_window(make_app):
    no_stops = Pos("BTCUSDT", "short", 0.1, 52716.7, 91.1, 53189.9)
    app = make_app(Reading(True, (no_stops,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])
    feed(app, [("a", 1000.5 + i) for i in range(1, 45)])
    assert len(app.reader.calls) <= 1 + 16                      # ≤ 30 с по разу в 2 с, дальше — только контроль


def test_visible_but_unverified_stops_are_reread_every_2s(make_app):
    """03.12: SL Раста 54 650 читался как 54 450 — строка видна, но не сходится. Бот считал «стопов нет» и
    перечитывал раз в минуту (верное чтение пришло через 14 мин). Теперь — раз в 2 с, пока не сойдётся."""
    no_stops = Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8, None, None, True)       # «стопов нет»
    unread = Reading(True, (Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8),), 1, tpsl_unread=True)
    with_stops = Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8, 52950.0, 54650.0, True)
    app = make_app(Reading(True, (no_stops,), 1), unread, unread, Reading(True, (with_stops,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])                    # базовая линия: стопов нет
    feed(app, [("b", 1100.0)])                                   # Раст поставил стопы — строка не сошлась
    feed(app, [("b", 1100.0 + i * 0.5) for i in range(1, 12)])   # 5.5 с той же картинки
    assert len(app.reader.calls) >= 4
    assert app.tracker.confirmed[("BTCUSDT", "short")].sl == 54650.0


def test_naked_alert_says_unread_not_no_stops(make_app):
    from copytrade.main import App
    no_stops = Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8, None, None, True)
    app = make_app(Reading(True, (no_stops,), 1))
    feed(app, [("a", 1000.0), ("a", 1000.5)])
    app.tracker.last_reading = Reading(True, (no_stops,), 1, tpsl_unread=True)
    (p,) = app.rast_for_alerts().values()
    assert not p.tpsl_known                                      # «строку TP/SL не прочитал», а не «стопов нет»


class RereadReader(FakeReader):
    """Умеет перечитать одну строку TP/SL: возвращает заданные чтения по очереди."""

    def __init__(self, *readings, rereads=()):
        super().__init__(*readings)
        self.rereads = list(rereads)
        self.reread_calls = 0

    def reread_tpsl(self, frame, last):
        self.reread_calls += 1
        return self.rereads.pop(0) if self.rereads else None


def test_unverified_stops_are_reread_without_full_panel_ocr(make_app):
    """04.12: перечитывание строки TP/SL — только её, а не всей панели (на сервере 0.2 с против 1–3 с)."""
    no_stops = Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8, None, None, True)
    unread = Reading(True, (Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8),), 1, tpsl_unread=True)
    with_stops = Reading(True, (Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8, 52950.0, 54650.0, True),), 1)
    app = make_app(Reading(True, (no_stops,), 1), unread)
    app.reader = RereadReader(Reading(True, (no_stops,), 1), unread, rereads=[unread, with_stops, with_stops])
    feed(app, [("a", 1000.0), ("a", 1000.5)])
    feed(app, [("b", 1100.0)])                                   # полное чтение: строка не сошлась
    full = len(app.reader.calls)
    app.last_balance = 1100.0                                     # баланс свежий — перечитывание без него
    feed(app, [("b", 1100.0 + i * 0.5) for i in range(1, 12)])
    assert app.reader.reread_calls >= 2 and len(app.reader.calls) == full
    assert app.tracker.confirmed[("BTCUSDT", "short")].sl == 54650.0


def test_slow_reads_do_not_eat_all_the_time(make_app):
    """С двумя позициями чтение шло 5–9 с — перечитывания стопов раз в 2 с занимали весь цикл."""
    unread = Reading(True, (Pos("BTCUSDT", "short", 0.05, 54131.6, 46.8, 54280.8),), 1, tpsl_unread=True)
    app = make_app(unread)
    feed(app, [("a", 1000.0), ("a", 1000.5)])
    n = len(app.reader.calls)
    app.ocr_dur = 6.0
    feed(app, [("a", 1000.5 + i * 0.5) for i in range(1, 21)])   # 10 с
    assert len(app.reader.calls) - n <= 1
