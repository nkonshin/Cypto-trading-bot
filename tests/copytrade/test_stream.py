"""Источник стрима: Kick в приоритете, Twitch — запасной; разбор мастер-плейлиста."""
import asyncio

import aiohttp
import pytest

from copytrade import stream
from copytrade.stream import Offline, StreamSource, best_variant

KICK_MASTER = """#EXTM3U
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="chunked",NAME="1080p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=6709128,RESOLUTION=1920x1080,CODECS="avc1.64002A,mp4a.40.2",VIDEO="chunked",FRAME-RATE=60.000
https://example.live-video.net/v1/playlist/best.m3u8
#EXT-X-MEDIA:TYPE=VIDEO,GROUP-ID="720p60",NAME="720p60",AUTOSELECT=YES,DEFAULT=YES
#EXT-X-STREAM-INF:BANDWIDTH=3422999,RESOLUTION=1280x720,CODECS="avc1.4D401F,mp4a.40.2",VIDEO="720p60",FRAME-RATE=60.000
https://example.live-video.net/v1/playlist/720.m3u8
"""


def test_best_variant_is_first_with_resolution():
    assert best_variant(KICK_MASTER) == ("https://example.live-video.net/v1/playlist/best.m3u8", 1920, 1080)
    with pytest.raises(Offline):
        best_variant("#EXTM3U\n")


def fake(result):
    async def resolver(session, channel):
        if isinstance(result, Exception):
            raise result
        return result
    return resolver


def test_kick_first_then_twitch(monkeypatch):
    live = ("u", 1920, 1080)
    monkeypatch.setattr(stream, "RESOLVERS", {"kick": fake(live), "twitch": fake(("t", 1720, 720))})
    assert asyncio.run(StreamSource("rast").resolve(None)) == ("kick", "u", 1920, 1080)
    monkeypatch.setattr(stream, "RESOLVERS", {"kick": fake(Offline("стрим не идёт")), "twitch": fake(("t", 1720, 720))})
    assert asyncio.run(StreamSource("rast").resolve(None)) == ("twitch", "t", 1720, 720)
    # Kick не ответил (сеть, Cloudflare) — тоже идём на Twitch, а не висим
    monkeypatch.setattr(stream, "RESOLVERS", {"kick": fake(aiohttp.ClientError("boom")), "twitch": fake(("t", 1, 1))})
    assert asyncio.run(StreamSource("rast").resolve(None))[0] == "twitch"


def test_offline_everywhere_names_each_platform(monkeypatch):
    monkeypatch.setattr(stream, "RESOLVERS", {"kick": fake(Offline("стрим не идёт")),
                                              "twitch": fake(Offline("стрим не идёт"))})
    with pytest.raises(Offline) as e:
        asyncio.run(StreamSource("rast").resolve(None))
    assert str(e.value) == "Kick: стрим не идёт; Twitch: стрим не идёт"


def test_platform_order_from_settings():
    assert StreamSource("rast", ["twitch"]).platforms == ("twitch",)
    assert StreamSource("rast", ["vk", "kick"]).platforms == ("kick",)          # неизвестные — пропускаем
    assert StreamSource("rast", []).platforms == ("kick",)


def test_stop_process_does_not_hang_on_unread_pipe():
    """03.12: стрим оборвался посреди кадра, в трубе осталось >128 КБ — чтение встало на паузу, и proc.wait()
    после kill ждал вечно: копировщик час ничего не видел. stop_process дочитывает трубу и всегда возвращается."""
    import sys

    async def go():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import sys,time; sys.stdout.buffer.write(b'x'*300_000); sys.stdout.flush(); time.sleep(60)",
            stdout=asyncio.subprocess.PIPE)
        await asyncio.sleep(0.5)
        await asyncio.wait_for(stream.stop_process(proc), 5)
        return proc.returncode

    assert asyncio.run(go()) is not None


# ---------- приём с низкой задержкой (#EXT-X-PREFETCH) ----------
from copytrade.stream import LowLatencyFeed, parse_media  # noqa: E402


def media(seq0, full, prefetch=(), pdt="2026-12-03T13:20:18.000Z", dur=4.0, tag="#EXT-X-PREFETCH:"):
    out = ["#EXTM3U", "#EXT-X-TARGETDURATION:6", f"#EXT-X-MEDIA-SEQUENCE:{seq0}", f"#EXT-X-PROGRAM-DATE-TIME:{pdt}"]
    for u in full:
        out += [f"#EXTINF:{dur},live", u]
    out += [tag + u for u in prefetch]
    return "\n".join(out) + "\n"


def test_parse_media_numbers_full_and_prefetch_segments():
    segs = parse_media(media(615, ["s615", "s616"], ["s617", "s618"]))
    assert [(s.seq, s.uri, s.prefetch) for s in segs] == [(615, "s615", False), (616, "s616", False),
                                                           (617, "s617", True), (618, "s618", True)]
    t0 = segs[0].pdt
    assert [round(s.pdt - t0, 3) for s in segs] == [0, 4, 8, 12]      # PDT пишущихся — по длине последнего
    twitch = parse_media(media(1, ["a"], ["b"], tag="#EXT-X-TWITCH-PREFETCH:"))
    assert [(s.uri, s.prefetch) for s in twitch] == [("a", False), ("b", True)]


class FakeHLS:
    """Сервер: плейлист меняется по ходу теста; сегменты отдаются кусками, prefetch — с задержкой (пишется)."""

    def __init__(self, playlists, chunks=3, fail_prefetch=()):
        self.playlists = list(playlists)
        self.i = 0
        self.chunks = chunks
        self.fail_prefetch = set(fail_prefetch)
        self.requests = []

    async def get_text(self, url):
        text = self.playlists[min(self.i, len(self.playlists) - 1)]
        self.i += 1
        return text

    async def get_stream(self, uri):
        self.requests.append(uri)
        if uri in self.fail_prefetch:                 # пока пишется — не отдаётся; готовый — отдаётся
            self.fail_prefetch.discard(uri)
            raise aiohttp.ClientError("404 ещё не готов")
        for k in range(self.chunks):
            await asyncio.sleep(0.005)
            yield f"{uri}.{k}|".encode()


def run_feed(server, n_segments, **kw):
    out = []

    async def go():
        feed = LowLatencyFeed(server.get_text, server.get_stream, "pl", poll=0.01, **kw)

        async def write(b):
            out.append(b.decode())
            if sum(x.endswith(f".{server.chunks - 1}|") for x in out) >= n_segments:
                raise StopAsyncIteration
        try:
            await asyncio.wait_for(feed.run(write), 5)
        except StopAsyncIteration:
            pass
        return feed
    feed = asyncio.run(go())
    return "".join(out), feed


def test_feed_starts_at_segment_being_written_and_keeps_order():
    """Старт — с первого пишущегося сегмента (а не на 3 сегмента позади, как ffmpeg); дальше строго по порядку."""
    server = FakeHLS([media(10, ["s10", "s11"], ["s12", "s13"]),
                      media(11, ["s11", "s12"], ["s13", "s14"]),
                      media(12, ["s12", "s13"], ["s14", "s15"])])
    data, _ = run_feed(server, 3)
    assert data == "s12.0|s12.1|s12.2|s13.0|s13.1|s13.2|s14.0|s14.1|s14.2|"


def test_feed_refetches_full_segment_when_prefetch_failed_before_any_byte():
    server = FakeHLS([media(10, ["s10"], ["s11", "s12"]), media(11, ["s11", "s12"], ["s13"])],
                     fail_prefetch={"s11"})
    data, _ = run_feed(server, 2)
    assert data.startswith("s11.0|s11.1|s11.2|s12.0|")
    assert server.requests.count("s11") == 2


def test_feed_jumps_ahead_when_fallen_out_of_playlist():
    server = FakeHLS([media(10, ["s10"], ["s11"]), media(30, ["s30"], ["s31", "s32"])], chunks=1)
    data, _ = run_feed(server, 2, ahead=1)
    assert data.startswith("s11.0|") and "s31.0|" in data and "s30" not in data


def test_feed_raises_when_stream_stalls():
    server = FakeHLS([media(10, ["s10"], ["s11"])], chunks=1)

    async def go():
        feed = LowLatencyFeed(server.get_text, server.get_stream, "pl", poll=0.01, stall=0.2)

        async def write(b):
            pass
        await asyncio.wait_for(feed.run(write), 5)
    with pytest.raises(stream.StreamStalled):
        asyncio.run(go())
