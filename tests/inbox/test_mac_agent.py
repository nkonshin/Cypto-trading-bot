"""Агент на Маке: очередь с сервера → расшифровка голосовых → bundle.md в ~/Inbox → доставка в сессию."""
import json
import os
import shutil

import pytest

from inbox.core import Bundle, Item
from inbox.mac_agent import Agent, delivery_message, iterm_script, parse_sessions, render_md, send_ok
from inbox.store import Store

T0 = 1_800_000_000.0
LIVE = [{"name": "Кортрос", "kind": "interactive", "status": "idle", "pid": "1"},
        {"name": "REHAU", "kind": "interactive", "status": "busy", "pid": "2"},
        {"kind": "interactive", "status": "idle", "pid": "3"}]


def bundle(target=None, **kw):
    b = Bundle(id="1209-120000-ab12", chat_id=1, created=T0, updated=T0, target=target, status="queued")
    b.items = [Item(kind="text", text="созвон в пятницу в 11", from_name="Анна (Кортрос)", date=T0 - 600,
                    forwarded=True),
               Item(kind="photo", text="макет", from_name="Анна (Кортрос)", date=T0 - 590, file="files/02_photo.jpg",
                    forwarded=True),
               Item(kind="voice", from_name="Иван", date=T0 - 580, file="files/03_voice.ogg", duration=42,
                    forwarded=True),
               Item(kind="document", from_name="Иван", date=T0 - 570, file_name="ТЗ.pdf", note="больше 20 МБ",
                    forwarded=True)]
    b.instruction = kw.get("instruction", [Item(kind="text", text="подготовь ответ Анне", from_name="Никита",
                                                date=T0)])
    return b


def test_render_md_keeps_order_authors_times_and_transcripts(tmp_path):
    b = bundle(instruction=[Item(kind="text", text="подготовь ответ"),
                            Item(kind="voice", file="files/04_voice.ogg", duration=9)])
    md = render_md(b.to_dict(), {"files/03_voice.ogg": "Привет, это Иван", "files/04_voice.ogg": "и про сроки"},
                   str(tmp_path))
    i1, i2, i3 = md.index("созвон в пятницу"), md.index("02_photo.jpg"), md.index("Привет, это Иван")
    assert i1 < i2 < i3
    assert "**Анна (Кортрос)** · 15.01 12:50" in md                  # время оригинала по Перми
    assert f"![макет]({tmp_path}/files/02_photo.jpg)" in md
    assert "🎤 голосовое 0:42" in md and "> Привет, это Иван" in md
    assert "ТЗ.pdf" in md and "больше 20 МБ" in md
    assert "## Указание Никиты" in md and "подготовь ответ" in md and "и про сроки" in md


def test_render_md_without_instruction_asks_to_summarize_and_wait(tmp_path):
    md = render_md(bundle(instruction=[]).to_dict(), {}, str(tmp_path))
    assert "Указания нет" in md and "жди" in md


def test_delivery_message_is_short_and_points_to_file():
    b = bundle(instruction=[Item(kind="text", text="ответь " + "очень " * 400)]).to_dict()
    m = delivery_message(b, "/Users/user/Inbox/x/bundle.md", {})
    assert len(m) <= 1500 and "/Users/user/Inbox/x/bundle.md" in m and "«ответь очень" in m and "Входящие" in m


def test_parse_sessions_keeps_named_with_status():
    assert parse_sessions(json.dumps(LIVE)) == [{"name": "Кортрос", "kind": "interactive", "status": "idle"},
                                                {"name": "REHAU", "kind": "interactive", "status": "busy"}]


def test_send_ok_reads_stream_json():
    ok = "\n".join(json.dumps(x) for x in [
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "SendMessage",
                                                       "input": {"to": "Кортрос"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "sent"}]}},
        {"type": "result", "is_error": False}])
    assert send_ok(ok)
    bad = ok.replace('"content": "sent"', '"content": "no such session", "is_error": true')
    assert not send_ok(bad) and not send_ok('{"type": "result", "is_error": false}')


def test_iterm_script_escapes_quotes():
    s = iterm_script('cd ~/Desktop && claude -n "имя" "прочитай \\"файл\\""')
    assert 'tell application "iTerm"' in s and 'write text "cd ~/Desktop && claude -n \\"имя\\"' in s


class FakeRemote:
    """Сервер в папке: та же раскладка, что у Store бота."""

    def __init__(self, root):
        self.store = Store(root)
        self.root = root
        self.fail = False
        self.puts = []

    def list_queue(self):
        if self.fail:
            raise OSError("ssh: connection refused")
        return sorted(os.listdir(os.path.join(self.root, "queue")))

    def fetch(self, bid, dest):
        shutil.copytree(self.store.bundle_dir(bid), dest, dirs_exist_ok=True)

    def put_json(self, rel, data):
        self.puts.append(rel)
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            json.dump(data, f, ensure_ascii=False)

    def finish(self, bid, result):
        self.put_json(f"results/{bid}.json", result)
        self.store.unqueue(bid)


class FakeRun:
    def __init__(self, sessions=LIVE, send_stream=None):
        self.calls = []
        self.sessions = sessions
        self.send_stream = send_stream if send_stream is not None else "\n".join(json.dumps(x) for x in [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t", "name": "SendMessage"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}}])

    def __call__(self, args, timeout=None):
        self.calls.append(args)
        if args[:2] == ["claude", "agents"]:
            return 0, json.dumps(self.sessions), ""
        if args[0] == "claude" and "-p" in args:
            return 0, self.send_stream, ""
        if args[0] == "osascript":
            return 0, "", ""
        return 1, "", "unexpected"


@pytest.fixture
def env(tmp_path):
    remote = FakeRemote(str(tmp_path / "server"))
    run = FakeRun()
    heard = []

    def whisper(path):
        heard.append(os.path.basename(path))
        return "расшифровка " + os.path.basename(path)
    clock = [T0]
    agent = Agent(remote, run, whisper, str(tmp_path / "Inbox"), clock=lambda: clock[0])
    return agent, remote, run, heard, clock, tmp_path


def queue(remote, b, files=("02_photo.jpg", "03_voice.ogg")):
    remote.store.save(b)
    d = remote.store.files_dir(b.id)
    for f in files:
        with open(os.path.join(d, f), "wb") as fh:
            fh.write(b"x")
    remote.store.enqueue(b)


def result(remote, bid):
    with open(os.path.join(remote.root, "results", bid + ".json")) as f:
        return json.load(f)


def test_sessions_and_heartbeat_pushed_every_30s(env):
    agent, remote, run, _, clock, _ = env
    agent.tick()
    clock[0] += 10
    agent.tick()
    assert remote.puts.count("sessions.json") == 1 and remote.puts.count("mac.json") == 1
    clock[0] += 25
    agent.tick()
    assert remote.puts.count("sessions.json") == 2
    assert remote.store.sessions()[0]["name"] == "Кортрос" and remote.store.mac_seen() == clock[0]


def test_bundle_delivered_to_live_session(env):
    agent, remote, run, heard, clock, tmp_path = env
    b = bundle(target={"type": "session", "name": "Кортрос"})
    queue(remote, b)
    agent.tick()
    assert heard == ["03_voice.ogg"]                                  # расшифрованы только голосовые
    (d,) = [x for x in os.listdir(tmp_path / "Inbox") if not x.startswith(".")]
    assert "Кортрос" in d
    md = open(tmp_path / "Inbox" / d / "bundle.md").read()
    assert "расшифровка 03_voice.ogg" in md and os.path.exists(tmp_path / "Inbox" / d / "files" / "02_photo.jpg")
    send = [c for c in run.calls if c[0] == "claude" and "-p" in c][0]
    assert send[send.index("-n") + 1] == "Входящие" and "SendMessage" in send[send.index("--allowedTools") + 1]
    assert "«Кортрос»" in send[-1] and "bundle.md" in send[-1]
    r = result(remote, b.id)
    assert r["ok"] and "Кортрос" in r["text"] and r["path"].endswith(d)
    assert remote.list_queue() == []
    agent.tick()                                                      # второй раз не доставляет
    assert len([c for c in run.calls if "-p" in c]) == 1


def test_missing_session_fails_without_sending(env):
    agent, remote, run, _, _, _ = env
    b = bundle(target={"type": "session", "name": "Горбилет"})
    queue(remote, b)
    agent.tick()
    r = result(remote, b.id)
    assert not r["ok"] and "Горбилет" in r["text"] and "нет среди открытых" in r["text"]
    assert not [c for c in run.calls if "-p" in c]


def test_send_failure_reported(env):
    agent, remote, run, _, _, _ = env
    run.send_stream = json.dumps({"type": "result", "is_error": True, "result": "boom"})
    b = bundle(target={"type": "session", "name": "Кортрос"})
    queue(remote, b)
    agent.tick()
    assert not result(remote, b.id)["ok"]


def test_new_session_opens_iterm_tab_with_its_first_message(env):
    agent, remote, run, _, _, tmp_path = env
    b = bundle(target={"type": "new", "name": "Кортрос — ответ Анне"})
    queue(remote, b)
    agent.tick()
    (osa,) = [c for c in run.calls if c[0] == "osascript"]
    script = osa[-1]
    assert "claude --dangerously-skip-permissions -n" in script and "Кортрос — ответ Анне" in script
    assert "bundle.md" in script
    r = result(remote, b.id)
    assert r["ok"] and "новой вкладке iTerm" in r["text"]


def test_server_unreachable_is_retried_next_tick(env):
    agent, remote, run, _, _, _ = env
    b = bundle(target={"type": "session", "name": "Кортрос"})
    queue(remote, b)
    remote.fail = True
    agent.tick()
    assert not os.path.exists(os.path.join(remote.root, "results", b.id + ".json"))
    remote.fail = False
    agent.tick()
    assert result(remote, b.id)["ok"]


def test_whisper_failure_does_not_block_delivery(env):
    agent, remote, run, _, _, tmp_path = env

    def broken(path):
        raise RuntimeError("model missing")
    agent.whisper = broken
    b = bundle(target={"type": "session", "name": "Кортрос"})
    queue(remote, b)
    agent.tick()
    assert result(remote, b.id)["ok"]
    (d,) = [x for x in os.listdir(tmp_path / "Inbox") if not x.startswith(".")]
    assert "не расшифровалось" in open(tmp_path / "Inbox" / d / "bundle.md").read()


def test_redelivery_to_another_session_reuses_local_folder(env):
    agent, remote, run, _, _, tmp_path = env
    b = bundle(target={"type": "session", "name": "Горбилет"})
    queue(remote, b)
    agent.tick()                                                      # сессии нет — ошибка
    b.target = {"type": "session", "name": "Кортрос"}
    remote.store.save(b)
    remote.store.enqueue(b)
    agent.tick()
    dirs = [x for x in os.listdir(tmp_path / "Inbox") if not x.startswith(".")]
    assert len(dirs) == 1 and "Кортрос" in dirs[0] and result(remote, b.id)["ok"]
