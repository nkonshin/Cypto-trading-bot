"""Агент на Маке: очередь входящих с сервера → ~/Inbox → расшифровка голосовых → доставка в сессию Claude Code.

Запуск: launchd `com.user.tg-inbox` (scripts/inbox/install_mac.sh). Раз в 2 с — очередь на сервере, раз в 30 с —
живые сессии (`claude agents --json`) и отметка «Мак на связи» для бота.
Доставка в открытую сессию — разовый `claude -p -n Входящие` с инструментом SendMessage (у получателя сообщение
приходит «от сессии Входящие»; правило в общей памяти: это пересылки и указания Никиты). Новая сессия — вкладка
iTerm, где пачка — её первое сообщение (то есть сообщение самого Никиты).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Callable, Optional

log = logging.getLogger("tg-inbox")
PERM = 5 * 3600
SENDER = "Входящие"
SESSIONS_EVERY = 30
TICK = 2.0
AUDIO_KINDS = ("voice", "audio", "video_note", "video")
MSG_LIMIT = 1500
REMOTE_BASE = "/var/lib/docker/volumes/crypto-bot_bot-data/_data/inbox"
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ControlMaster=auto",
            "-o", "ControlPath=~/.ssh/cm-tg-inbox-%r@%h:%p", "-o", "ControlPersist=600"]
ICONS = {"photo": "🖼", "document": "📎", "video": "🎬", "video_note": "⭕️", "voice": "🎤", "audio": "🎵",
         "sticker": "🙂"}
NAMES = {"photo": "фото", "document": "файл", "video": "видео", "video_note": "кружок", "voice": "голосовое",
         "audio": "аудио", "sticker": "стикер"}


def _ts(t: float, fmt: str = "%d.%m %H:%M") -> str:
    return time.strftime(fmt, time.gmtime(t + PERM))


def _dur(sec: int) -> str:
    return f"{int(sec) // 60}:{int(sec) % 60:02d}"


# ---------- bundle.md ----------
def _item_md(it: dict, base: str, transcripts: dict, header: bool = True) -> str:
    kind, text, f = it.get("kind", "text"), (it.get("text") or "").strip(), it.get("file") or ""
    lines = []
    if header:
        lines.append(f"**{it.get('from_name') or '?'}** · {_ts(it.get('date') or 0)}")
    if kind == "text":
        lines.append(text)
    else:
        tag = f"{ICONS.get(kind, '📎')} {NAMES.get(kind, 'вложение')}"
        if it.get("file_name"):
            tag += f" {it['file_name']}"
        if it.get("duration"):
            tag += f" {_dur(it['duration'])}"
        if it.get("note"):
            tag += f" ({it['note']})"
        path = os.path.join(base, f) if f else ""
        if kind in ("photo", "sticker") and path:
            lines.append(f"![{text or NAMES.get(kind)}]({path})")
            if text:
                lines.append(text)
        else:
            lines.append(tag + (f": {path}" if path else ""))
            if text:
                lines.append(text)
        if kind in AUDIO_KINDS and f:
            lines.append("> " + (transcripts.get(f) or "(расшифровки нет)").replace("\n", "\n> "))
    return "\n".join(lines)


def render_md(b: dict, transcripts: dict, base: str) -> str:
    items = b.get("items") or []
    instr = b.get("instruction") or []
    out = [f"# Пересылка из Telegram — {_ts(b.get('created') or time.time(), '%d.%m.%Y %H:%M')} (Пермь)", "",
           f"Никита переслал боту сообщения из Telegram. Папка: {base} (файлы — в `files/`).",
           "Время — оригинальных сообщений, пермское.", ""]
    if items:
        out += ["## Сообщения", ""]
        for it in items:
            out += [_item_md(it, base, transcripts), ""]
    if instr:
        out += ["## Указание Никиты", ""]
        for it in instr:
            if it.get("kind") == "text":
                out.append((it.get("text") or "").strip())
            else:
                out.append(f"🎤 голосом {_dur(it.get('duration') or 0)}: "
                           + (transcripts.get(it.get("file") or "") or "(расшифровки нет)"))
            out.append("")
    else:
        out += ["## Указания нет", "",
                "Прочитай пачку, коротко напиши Никите, что в ней и что из неё следует, и жди его указаний.", ""]
    return "\n".join(out).rstrip() + "\n"


def instruction_text(b: dict, transcripts: dict) -> str:
    parts = []
    for it in b.get("instruction") or []:
        if it.get("kind") == "text":
            parts.append((it.get("text") or "").strip())
        else:
            parts.append(transcripts.get(it.get("file") or "") or "(голосом, расшифровки нет)")
    return " ".join(p for p in parts if p)


def _summary(b: dict) -> str:
    items = b.get("items") or []
    authors = sorted({i.get("from_name") for i in items if i.get("from_name")})
    counts = {}
    for i in items:
        if i.get("kind") != "text":
            counts[i["kind"]] = counts.get(i["kind"], 0) + 1
    s = f"{len(items)} сообщ." + (" от " + ", ".join(authors[:4]) if authors else "")
    if counts:
        s += " (" + ", ".join(f"{c} {NAMES.get(k, k)}" for k, c in counts.items()) + ")"
    return s


def delivery_message(b: dict, md_path: str, transcripts: dict) -> str:
    """Короткое сообщение сессии: что пришло, где файл, указание. Полностью — в bundle.md."""
    head = (f"📥 Пересылка Никиты через «{SENDER}» (его сообщения из Telegram и его указание — см. правило в памяти): "
            f"{_summary(b)}. Целиком, с расшифровками голосовых, — в файле {md_path} (фото и файлы рядом, в files/).")
    instr = instruction_text(b, transcripts)
    tail = "Прочитай файл и выполни." if instr else "Указания нет: прочитай, кратко скажи, что там, и жди Никиту."
    if instr:
        room = MSG_LIMIT - len(head) - len(tail) - 40
        if len(instr) > room:
            instr = instr[:room] + "… (полностью — в файле)"
        return f"{head}\nУказание: «{instr}»\n{tail}"
    return f"{head}\n{tail}"


# ---------- сессии, доставка ----------
def parse_sessions(raw: str) -> list:
    out = []
    for s in json.loads(raw or "[]"):
        if s.get("name"):
            out.append({"name": s["name"], "kind": s.get("kind", ""), "status": s.get("status", "")})
    return out


def send_ok(stream: str) -> bool:
    """В выводе `claude -p --output-format stream-json` есть вызов SendMessage и его результат без ошибки."""
    ids, ok = set(), False
    for line in (stream or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        content = ((ev.get("message") or {}).get("content")) or []
        if not isinstance(content, list):
            continue
        for c in content:
            if c.get("type") == "tool_use" and c.get("name") == "SendMessage":
                ids.add(c.get("id"))
            if c.get("type") == "tool_result" and c.get("tool_use_id") in ids:
                ok = not c.get("is_error")
    return ok


def iterm_script(cmd: str) -> str:
    esc = cmd.replace("\\", "\\\\").replace('"', '\\"')
    return f'''tell application "iTerm"
    activate
    if (count of windows) = 0 then
        create window with default profile
    else
        tell current window to create tab with default profile
    end if
    tell current session of current window to write text "{esc}"
end tell'''


def _safe(name: str) -> str:
    return re.sub(r'[/\\:*?"<>|\n]+', " ", name).strip()[:60] or "пересылка"


class Agent:
    def __init__(self, remote, run: Callable, whisper: Callable, inbox_root: str,
                 clock: Callable[[], float] = time.time):
        self.remote, self.run, self.whisper, self.root, self.clock = remote, run, whisper, inbox_root, clock
        self._sessions_at = 0.0
        os.makedirs(os.path.join(self.root, ".incoming"), exist_ok=True)

    # сессии
    def live_sessions(self) -> list:
        rc, out, err = self.run(["claude", "agents", "--json"], timeout=60)
        if rc != 0:
            raise RuntimeError(f"claude agents: {err.strip()[:200]}")
        return parse_sessions(out)

    def tick(self) -> None:
        now = self.clock()
        try:
            if now - self._sessions_at >= SESSIONS_EVERY:
                sessions = self.live_sessions()
                self.remote.put_json("sessions.json", {"updated": now, "sessions": sessions})
                self.remote.put_json("mac.json", {"seen": now, "host": os.uname().nodename})
                self._sessions_at = now
            queue = self.remote.list_queue()
        except Exception as e:
            log.warning("сервер/сессии: %r", e)
            return
        for bid in queue:
            try:
                self.handle(bid)
            except Exception as e:                       # сбой связи — повторю на следующем тике
                log.exception("пачка %s: %r", bid, e)

    # одна пачка
    def _local_dir(self, bid: str, b: dict) -> str:
        """Папка пачки на Маке: «<дата время> <куда>»; при повторной доставке — та же, переименованная."""
        target = (b.get("target") or {}).get("name") or "пересылка"
        name = f"{_ts(b.get('created') or self.clock(), '%Y-%m-%d %H-%M')} {_safe(target)}"
        want = os.path.join(self.root, name)
        for d in os.listdir(self.root):
            p = os.path.join(self.root, d)
            if d.startswith(".") or not os.path.isdir(p):
                continue
            try:
                with open(os.path.join(p, ".id")) as f:
                    if f.read().strip() == bid:
                        if p != want and not os.path.exists(want):
                            os.rename(p, want)
                            return want
                        return p
            except OSError:
                continue
        return want

    def handle(self, bid: str) -> None:
        tmp = os.path.join(self.root, ".incoming", bid)
        self.remote.fetch(bid, tmp)
        with open(os.path.join(tmp, "bundle.json"), encoding="utf-8") as f:
            b = json.load(f)
        dest = self._local_dir(bid, b)
        os.makedirs(dest, exist_ok=True)
        shutil.copytree(tmp, dest, dirs_exist_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)
        with open(os.path.join(dest, ".id"), "w") as f:
            f.write(bid)
        transcripts = {}
        for it in (b.get("items") or []) + (b.get("instruction") or []):
            if it.get("kind") in AUDIO_KINDS and it.get("file") and it["file"] not in transcripts:
                try:
                    transcripts[it["file"]] = (self.whisper(os.path.join(dest, it["file"])) or "").strip()
                except Exception as e:
                    log.warning("whisper %s: %r", it["file"], e)
                    transcripts[it["file"]] = f"(не расшифровалось: {e})"
        md_path = os.path.join(dest, "bundle.md")
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(render_md(b, transcripts, dest))
        target = b.get("target") or {}
        ok, text = self.deliver(target, b, md_path, transcripts)
        self.remote.finish(bid, {"id": bid, "ok": ok, "text": text, "path": dest.replace(os.path.expanduser("~"), "~"),
                                 "at": self.clock()})
        log.info("пачка %s → %s: %s", bid, target, text)

    def deliver(self, target: dict, b: dict, md_path: str, transcripts: dict):
        name = (target.get("name") or "").strip()
        if target.get("type") == "new":
            prompt = (f"Никита переслал из Telegram пачку сообщений — она в файле {md_path} (фото и файлы рядом, "
                      f"в папке files). Прочитай файл и выполни его указание из раздела «Указание Никиты»; "
                      f"если указания нет — кратко перескажи и жди.")
            cmd = f"cd ~/Desktop && claude --dangerously-skip-permissions -n {shlex.quote(name)} {shlex.quote(prompt)}"
            rc, out, err = self.run(["osascript", "-e", iterm_script(cmd)], timeout=60)
            if rc != 0:
                return False, f"не открыл вкладку iTerm: {(err or out).strip()[:200]}"
            return True, f"Открыл новую сессию «{name}» в новой вкладке iTerm"
        live = [s["name"] for s in self.live_sessions()]
        if name not in live:
            return False, f"сессии «{name}» нет среди открытых на Маке"
        msg = delivery_message(b, md_path, transcripts)
        prompt = (f"Вызови инструмент SendMessage ровно один раз: получатель — сессия «{name}», текст — всё, что между "
                  f"строками ===, дословно, без изменений и без своих добавлений. Больше ничего не делай.\n===\n"
                  f"{msg}\n===")
        rc, out, err = self.run(["claude", "-p", "-n", SENDER, "--model", "haiku", "--dangerously-skip-permissions",
                                 "--allowedTools", "SendMessage", "--output-format", "stream-json", "--verbose",
                                 "--", prompt], timeout=180)
        if rc == 0 and send_ok(out):
            return True, f"Доставлено в «{name}»"
        return False, f"не доставилось в «{name}»: {(err or out).strip()[-200:] or 'нет подтверждения'}"


# ---------- боевые зависимости ----------
class SSHRemote:
    def __init__(self, host: str = "vps", base: str = REMOTE_BASE):
        self.host, self.base = host, base

    def _ssh(self, cmd: str, stdin: Optional[bytes] = None) -> str:
        r = subprocess.run(["ssh", *SSH_OPTS, self.host, cmd], input=stdin, capture_output=True, timeout=60)
        if r.returncode != 0:
            raise OSError(f"ssh {cmd[:60]}: {r.stderr.decode(errors='replace').strip()[:200]}")
        return r.stdout.decode()

    def list_queue(self) -> list:
        out = self._ssh(f"mkdir -p {self.base}/queue && ls -1 {self.base}/queue")
        return [x for x in out.split() if x and not x.startswith(".")]

    def fetch(self, bid: str, dest: str) -> None:
        os.makedirs(dest, exist_ok=True)
        r = subprocess.run(["rsync", "-a", "-e", "ssh " + " ".join(SSH_OPTS),
                            f"{self.host}:{self.base}/bundles/{bid}/", dest + "/"], capture_output=True, timeout=300)
        if r.returncode != 0:
            raise OSError(f"rsync {bid}: {r.stderr.decode(errors='replace').strip()[:200]}")

    def put_json(self, rel: str, data) -> None:
        path = f"{self.base}/{rel}"
        self._ssh(f"mkdir -p $(dirname {shlex.quote(path)}) && cat > {shlex.quote(path)}.tmp && "
                  f"mv {shlex.quote(path)}.tmp {shlex.quote(path)}", json.dumps(data, ensure_ascii=False).encode())

    def finish(self, bid: str, result: dict) -> None:
        self.put_json(f"results/{bid}.json", result)
        self._ssh(f"rm -f {self.base}/queue/{shlex.quote(bid)}")


def run_cmd(args: list, timeout: Optional[float] = None):
    env = dict(os.environ)
    env["PATH"] = os.path.expanduser("~/.local/bin") + ":/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "")
    try:
        r = subprocess.run(args, capture_output=True, timeout=timeout, env=env, cwd=os.path.expanduser("~"))
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout {timeout}s"
    return r.returncode, r.stdout.decode(errors="replace"), r.stderr.decode(errors="replace")


def mlx_whisper_fn(model: str = "mlx-community/whisper-large-v3-turbo") -> Callable[[str], str]:
    def transcribe(path: str) -> str:
        import mlx_whisper
        return mlx_whisper.transcribe(path, path_or_hf_repo=model)["text"]
    return transcribe


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    agent = Agent(SSHRemote(os.environ.get("TG_INBOX_HOST", "vps")), run_cmd, mlx_whisper_fn(),
                  os.path.expanduser(os.environ.get("TG_INBOX_DIR", "~/Inbox")))
    log.info("агент входящих запущен: %s", agent.root)
    while True:
        agent.tick()
        time.sleep(TICK)


if __name__ == "__main__":
    main()
