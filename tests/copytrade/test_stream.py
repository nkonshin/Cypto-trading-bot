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
