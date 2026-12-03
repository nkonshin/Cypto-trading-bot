"""Поток Раста: Kick или Twitch — где он сейчас в эфире (по порядку из COPY_PLATFORMS) → кадры через ffmpeg.

Twitch: токен с playerType=embed (без предролл-рекламы). Kick: публичный API канала отдаёт playback_url —
мастер-плейлист Amazon IVS того же вида, что у Twitch, лучший вариант в нём первый.

Задержка (замер 03.12, Kick): сегменты по 4.17 с, ключевой кадр — один на сегмент. ffmpeg, читающий плейлист
сам, берёт только готовые сегменты и перезапрашивает плейлист раз в несколько секунд: ключевой кадр приходил
через ~6 с после сервера, следующий — ещё через 4.2 с. Плеер в браузере качает сегменты из #EXT-X-PREFETCH,
пока сервер их пишет (первый байт — через 0.1 с). LowLatencyFeed делает так же и кормит ffmpeg байтами через
stdin, а ffmpeg декодирует все опорные кадры и отдаёт FPS кадров в секунду.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import random
import time
import urllib.parse
from typing import AsyncIterator, Awaitable, Callable, NamedTuple, Optional, Tuple

import aiohttp
import numpy as np

log = logging.getLogger("copier.stream")

TWITCH_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
TOKEN_QUERY = ("query($login:String!,$pt:String!){streamPlaybackAccessToken(channelName:$login,params:"
               "{platform:\"web\",playerBackend:\"mediaplayer\",playerType:$pt}){value signature}}")
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
NAMES = {"kick": "Kick", "twitch": "Twitch"}
FPS = float(os.environ.get("COPY_FPS", "5"))            # кадров в секунду на распознавание
LOW_LATENCY = os.environ.get("COPY_STREAM", "lowlatency") != "ffmpeg"   # ffmpeg — прежний приём, на крайний случай
PREFETCH = ("#EXT-X-PREFETCH:", "#EXT-X-TWITCH-PREFETCH:")


class Offline(Exception):
    pass


class StreamStalled(Exception):
    """Плейлист не растёт / сегмент не идёт — переподключиться."""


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


class Seg(NamedTuple):
    seq: int
    uri: str
    pdt: Optional[float]      # начало сегмента на сервере (unix), если плейлист его пишет
    prefetch: bool            # сегмент ещё пишется: сервер отдаёт его по мере записи


def _iso(v: str) -> Optional[float]:
    try:
        return dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def parse_media(text: str) -> list:
    """Сегменты медиаплейлиста по порядку: готовые (#EXTINF) и пишущиеся (#EXT-X-PREFETCH / TWITCH-PREFETCH)."""
    seq0, segs, pdt, dur, last = 0, [], None, None, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq0 = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = _iso(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            dur = float(line[8:].split(",")[0])
        elif line.startswith(PREFETCH):
            segs.append(Seg(seq0 + len(segs), line.split(":", 1)[1], pdt, True))
            pdt = pdt + last if pdt is not None and last else None
        elif line and not line.startswith("#"):
            segs.append(Seg(seq0 + len(segs), line, pdt, False))
            last = dur or last
            pdt = pdt + dur if pdt is not None and dur else None
            dur = None
    return segs


class LowLatencyFeed:
    """Байты сегментов HLS строго по порядку и как можно раньше.

    Старт — с первого пишущегося сегмента: он начинается с ключевого кадра, уже записанная часть приходит сразу,
    дальше — по мере записи. Следующие `ahead` сегментов запрашиваются заранее (сервер держит запрос, пока не
    начнёт писать). Плейлист — раз в `poll` с. Prefetch не отдался ни байтом — берём тот же сегмент готовым;
    оборвался посередине — остаток пропускаем (каждый сегмент начинается с ключевого кадра, декодер догонит).
    Отстали за окно плейлиста — прыжок к свежему. Плейлист не растёт `stall` с — StreamStalled."""

    def __init__(self, get_text: Callable[[str], Awaitable[str]], get_stream: Callable[[str], AsyncIterator[bytes]],
                 url: str, poll: float = 0.5, ahead: int = 2, stall: float = 20.0, chunk_timeout: float = 15.0):
        self.get_text, self.get_stream, self.url = get_text, get_stream, url
        self.poll, self.ahead, self.stall, self.chunk_timeout = poll, ahead, stall, chunk_timeout
        self.known: dict = {}            # seq -> Seg (последнее, что сказал плейлист)
        self.dl: dict = {}               # seq -> (очередь кусков, задача, uri)
        self.cur = None                  # какой сегмент сейчас отдаём
        self.start_seq = None
        self.error: Optional[BaseException] = None
        self.updated = asyncio.Event()
        self.lag: Optional[float] = None     # первый байт сегмента − его начало на сервере, с
        self.grew_at = time.time()

    async def _refresh(self) -> None:
        segs = parse_media(await self.get_text(self.url))
        if not segs:
            return
        top = max(self.known) if self.known else -1
        self.known = {s.seq: s for s in segs}
        if segs[-1].seq > top:
            self.grew_at = time.time()
        self._start_ahead()
        self.updated.set()

    async def _poll_loop(self) -> None:
        fails = 0
        while True:
            await asyncio.sleep(self.poll)
            try:
                await self._refresh()
                fails = 0
            except Exception as e:
                fails += 1
                if fails * self.poll >= self.stall:
                    self.error = StreamStalled(f"плейлист не отвечает: {e!r}")
            if self.error is None and time.time() - self.grew_at > self.stall:
                self.error = StreamStalled(f"новых сегментов нет {self.stall:.0f} с")
            if self.error is not None:
                self.updated.set()
                return

    def _start(self, seg: Seg) -> None:
        if seg.seq in self.dl:
            return
        q: asyncio.Queue = asyncio.Queue()

        async def pull():
            try:
                async for chunk in self.get_stream(seg.uri):
                    q.put_nowait(chunk)
                q.put_nowait(None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                q.put_nowait(e)
        self.dl[seg.seq] = (q, asyncio.create_task(pull()), seg.uri)

    def _start_ahead(self) -> None:
        if self.cur is None:
            return
        for seq in range(self.cur, self.cur + self.ahead):
            if seq in self.known:
                self._start(self.known[seq])

    def _drop(self, seq: int) -> None:
        item = self.dl.pop(seq, None)
        if item:
            item[1].cancel()

    async def _wait_for(self, seq: int) -> Optional[Seg]:
        """Сегмент seq, когда он появится в плейлисте; None — он уже выпал из окна."""
        while True:
            if self.error is not None:
                raise self.error
            if seq in self.known:
                return self.known[seq]
            if self.known and seq < min(self.known):
                return None
            self.updated.clear()
            await self.updated.wait()

    async def _pipe(self, seg: Seg, write) -> None:
        self._start(seg)
        sent, retried, first = 0, False, True
        while True:
            q, task, uri = self.dl[seg.seq]
            try:
                item = await asyncio.wait_for(q.get(), self.chunk_timeout)
            except asyncio.TimeoutError:
                raise StreamStalled(f"сегмент {seg.seq} не идёт {self.chunk_timeout:.0f} с")
            if item is None:
                return
            if isinstance(item, Exception):
                full = self.known.get(seg.seq)
                if sent == 0 and not retried:
                    retried = True
                    while full is None or full.prefetch:        # ждём, пока сегмент станет готовым в плейлисте
                        if self.error is not None:
                            raise self.error
                        if self.known and seg.seq < min(self.known):
                            return
                        self.updated.clear()
                        await self.updated.wait()
                        full = self.known.get(seg.seq)
                    self._drop(seg.seq)
                    self._start(full)
                    continue
                log.info("сегмент %s оборвался (%r), остаток пропускаю", seg.seq, item)
                return
            if first:
                first = False
                if seg.pdt is not None:
                    self.lag = time.time() - seg.pdt
            sent += len(item)
            await write(item)

    async def run(self, write: Callable[[bytes], Awaitable]) -> None:
        await self._refresh()
        if not self.known:
            raise StreamStalled("пустой медиаплейлист")
        segs = sorted(self.known.values())
        start = next((x for x in segs if x.prefetch), segs[-1])
        self.cur = self.start_seq = start.seq
        self._start_ahead()
        poller = asyncio.create_task(self._poll_loop())
        try:
            while True:
                seg = await self._wait_for(self.cur)
                if seg is None:
                    fresh = sorted(self.known.values())
                    jump = next((x for x in fresh if x.prefetch), fresh[-1])
                    log.info("отстал: сегмента %s уже нет в плейлисте, прыгаю на %s", self.cur, jump.seq)
                    for k in list(self.dl):
                        self._drop(k)
                    self.cur = jump.seq
                    continue
                self._start_ahead()
                await self._pipe(seg, write)
                self._drop(seg.seq)
                self.cur += 1
                self._start_ahead()
        finally:
            poller.cancel()
            for k in list(self.dl):
                self._drop(k)


class StreamSource:
    """Отдаёт кадры (FPS в секунду, с низкой задержкой) как BGR numpy. Сам переподключается и выбирает площадку."""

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

    @property
    def lag(self) -> Optional[float]:
        """Насколько приём отстаёт от сервера стрима (первый байт сегмента − его начало), с; None — неизвестно."""
        feed = getattr(self, "feed", None)
        return feed.lag if feed is not None else None

    @staticmethod
    def ffmpeg_args(url: Optional[str] = None) -> list:
        if url:       # прежний приём: ffmpeg сам читает плейлист, только ключевые кадры (раз в 4.2 с, +6 с задержки)
            return ["ffmpeg", "-loglevel", "error", "-skip_frame", "nokey", "-i", url, "-vsync", "vfr",
                    "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
        # байты из LowLatencyFeed; B-кадры (2/3 всех) не декодируются — CPU ~20% одного ядра на 1080p60
        return ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer", "-probesize", "1000000",
                "-analyzeduration", "1000000", "-threads", "1", "-skip_frame", "noref", "-f", "mpegts",
                "-i", "pipe:0", "-an", "-vf", f"fps={FPS:g}", "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"]

    async def frames(self) -> AsyncIterator[np.ndarray]:
        while True:
            proc: Optional[asyncio.subprocess.Process] = None
            feeder: Optional[asyncio.Task] = None
            session: Optional[aiohttp.ClientSession] = None
            self.feed = None
            try:
                conn = aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver())   # системный DNS, без c-ares
                session = aiohttp.ClientSession(connector=conn)
                async with asyncio.timeout(15):
                    platform, url, w, h = await self.resolve(session)
                if LOW_LATENCY:
                    proc = await asyncio.create_subprocess_exec(
                        *self.ffmpeg_args(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL)
                    self.feed = LowLatencyFeed(*_http(session), url)
                    feeder = asyncio.create_task(self.feed.run(_writer(proc)))
                    feeder.add_done_callback(lambda _t, p=proc: _close_stdin(p))   # конец подачи → ffmpeg выйдет
                else:
                    proc = await asyncio.create_subprocess_exec(
                        *self.ffmpeg_args(url), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                n = w * h * 3
                self.platform = platform
                log.info("поток %s/%s %dx%d, %s", NAMES[platform], self.channel, w, h,
                         f"низкая задержка, {FPS:g} кадр/с" if LOW_LATENCY else "ключевые кадры")
                logged = time.time()
                while True:
                    buf = await asyncio.wait_for(proc.stdout.readexactly(n), 30)
                    self.online = True
                    self.last_frame_at = asyncio.get_running_loop().time()
                    if self.lag is not None and time.time() - logged > 300:
                        logged = time.time()
                        log.info("приём отстаёт от сервера стрима на %.2f с", self.lag)
                    yield np.frombuffer(buf, np.uint8).reshape(h, w, 3)
            except Offline as e:
                self.online = False
                self.platform = ""
                self.last_error = str(e)
                log.info("офлайн: %s", e)
                await asyncio.sleep(30)
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, aiohttp.ClientError, json.JSONDecodeError,
                    StreamStalled, OSError) as e:
                if feeder is not None and feeder.done() and not feeder.cancelled() and feeder.exception():
                    e = feeder.exception()                # настоящая причина — у подачи сегментов
                self.online = False
                self.last_error = repr(e)
                log.warning("поток прервался: %r", e)
                await asyncio.sleep(3)
            finally:
                if feeder is not None:
                    feeder.cancel()
                    try:
                        await feeder
                    except BaseException:
                        pass
                if proc:
                    await stop_process(proc)
                if session is not None:
                    await session.close()


def _http(session: aiohttp.ClientSession):
    """(get_text, get_stream) для LowLatencyFeed поверх одной сессии: плейлист — до 5 с на ответ, сегмент — без
    общего лимита (prefetch-запрос висит, пока сегмент пишется), но не больше 10 с тишины."""
    headers = {"User-Agent": BROWSER_UA}

    async def get_text(url: str) -> str:
        async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=5)) as r:
            if r.status != 200:
                raise aiohttp.ClientError(f"плейлист ответил {r.status}")
            return await r.text()

    async def get_stream(uri: str):
        async with session.get(uri, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=None, sock_connect=5, sock_read=10)) as r:
            if r.status != 200:
                raise aiohttp.ClientError(f"сегмент ответил {r.status}")
            async for chunk in r.content.iter_any():
                yield chunk
    return get_text, get_stream


def _writer(proc: asyncio.subprocess.Process):
    async def write(b: bytes) -> None:
        proc.stdin.write(b)
        await proc.stdin.drain()
    return write


def _close_stdin(proc: asyncio.subprocess.Process) -> None:
    try:
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
    except Exception:
        pass
