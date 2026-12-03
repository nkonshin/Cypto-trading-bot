"""Поток Раста: Kick или Twitch — где он сейчас в эфире (по порядку из COPY_PLATFORMS) → ключевые кадры через ffmpeg.

Twitch: токен с playerType=embed (без предролл-рекламы). Kick: публичный API канала отдаёт playback_url —
мастер-плейлист Amazon IVS того же вида, что у Twitch, лучший вариант в нём первый.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import urllib.parse
from typing import AsyncIterator, Optional, Tuple

import aiohttp
import numpy as np

log = logging.getLogger("copier.stream")

TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TOKEN_QUERY = ("query($login:String!,$pt:String!){streamPlaybackAccessToken(channelName:$login,params:"
               "{platform:\"web\",playerBackend:\"mediaplayer\",playerType:$pt}){value signature}}")
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
NAMES = {"kick": "Kick", "twitch": "Twitch"}


class Offline(Exception):
    pass


def best_variant(master: str) -> Tuple[str, int, int]:
    """URL медиаплейлиста лучшего качества (первый вариант с разрешением) и его разрешение."""
    lines = master.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF") and "RESOLUTION=" in line:
            w, h = line.split("RESOLUTION=")[1].split(",")[0].split("x")
            return lines[i + 1], int(w), int(h)
    raise Offline("пустой плейлист")


async def twitch_playlist(session: aiohttp.ClientSession, channel: str, player_type: str = "embed"):
    body = {"query": TOKEN_QUERY, "variables": {"login": channel, "pt": player_type}}
    async with session.post("https://gql.twitch.tv/gql", json=body, headers={"Client-ID": TWITCH_CLIENT_ID}) as r:
        tok = (await r.json())["data"]["streamPlaybackAccessToken"]
    if not tok:
        raise Offline("нет токена")
    params = {"allow_source": "true", "p": str(random.randint(0, 9999999)), "player_backend": "mediaplayer",
              "supported_codecs": "avc1", "sig": tok["signature"], "token": tok["value"]}
    url = f"https://usher.ttvnw.net/api/channel/hls/{channel}.m3u8?{urllib.parse.urlencode(params)}"
    async with session.get(url) as r:
        if r.status == 404:
            raise Offline("стрим не идёт")
        return best_variant(await r.text())


async def kick_playlist(session: aiohttp.ClientSession, channel: str):
    headers = {"Accept": "application/json", "User-Agent": BROWSER_UA}
    async with session.get(f"https://kick.com/api/v2/channels/{channel}", headers=headers) as r:
        if r.status != 200:
            raise Offline(f"API ответил {r.status}")
        d = await r.json(content_type=None)
    if not d.get("livestream") or not d.get("playback_url"):
        raise Offline("стрим не идёт")
    async with session.get(d["playback_url"], headers={"User-Agent": BROWSER_UA}) as r:
        if r.status != 200:
            raise Offline(f"плейлист ответил {r.status}")
        return best_variant(await r.text())


RESOLVERS = {"kick": kick_playlist, "twitch": twitch_playlist}


async def stop_process(proc: asyncio.subprocess.Process, timeout: float = 10) -> None:
    """Убить ffmpeg и дождаться выхода. Не proc.wait(): если в трубе осталось больше 128 КБ, asyncio ставит её чтение
    на паузу, конец трубы никто не видит, и wait() ждёт вечно (03.12 копировщик так час стоял слепой).
    communicate() дочитывает трубу до конца."""
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.communicate(), timeout)
    except Exception as e:                       # вплоть до таймаута — не висим, идём переподключаться
        log.warning("ffmpeg не закрылся чисто: %r", e)


class StreamSource:
    """Отдаёт ключевые кадры (≈ раз в 2 с) как BGR numpy. Сам переподключается и сам выбирает площадку."""

    def __init__(self, channel: str, platforms=("kick", "twitch")):
        self.channel = channel
        self.platforms = tuple(p for p in platforms if p in RESOLVERS) or ("kick",)
        self.online = False
        self.platform = ""            # где сейчас смотрим: "kick" | "twitch" | ""
        self.last_frame_at = 0.0
        self.last_error = ""

    async def resolve(self, session) -> Tuple[str, str, int, int]:
        """(площадка, URL медиаплейлиста, ширина, высота) первой площадки, где идёт эфир; иначе Offline."""
        errors = []
        for name in self.platforms:
            try:
                return (name, *await RESOLVERS[name](session, self.channel))
            except Offline as e:
                errors.append(f"{NAMES[name]}: {e}")
            except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, TypeError, ValueError) as e:
                errors.append(f"{NAMES[name]}: {e!r}")
        raise Offline("; ".join(errors))

    async def frames(self) -> AsyncIterator[np.ndarray]:
        timeout = aiohttp.ClientTimeout(total=15)
        while True:
            proc: Optional[asyncio.subprocess.Process] = None
            try:
                conn = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())   # системный DNS, без c-ares
                async with aiohttp.ClientSession(timeout=timeout, connector=conn) as s:
                    platform, url, w, h = await self.resolve(s)
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-loglevel", "error", "-skip_frame", "nokey", "-i", url, "-vsync", "vfr",
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                n = w * h * 3
                self.platform = platform
                log.info("поток %s/%s %dx%d", NAMES[platform], self.channel, w, h)
                while True:
                    buf = await asyncio.wait_for(proc.stdout.readexactly(n), 30)
                    self.online = True
                    self.last_frame_at = asyncio.get_running_loop().time()
                    yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
            except Offline as e:
                self.online = False
                self.platform = ""
                self.last_error = str(e)
                log.info("офлайн: %s", e)
                await asyncio.sleep(30)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, aiohttp.ClientError, json.JSONDecodeError) as e:
                self.online = False
                self.last_error = repr(e)
                log.warning("поток прервался: %r", e)
                await asyncio.sleep(3)
            finally:
                if proc:
                    await stop_process(proc)
