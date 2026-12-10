"""Access the local Codex daemon through its documented app-server protocol."""
import json
import os
from pathlib import Path
import time

from websockets.sync.client import unix_connect


class Codex:
    def __init__(self):
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        self.socket = home / "app-server-control" / "app-server-control.sock"
        self.request_id = 0

    def __enter__(self):
        self.ws = unix_connect(path=str(self.socket), uri="ws://localhost", open_timeout=5,
                               close_timeout=1, max_size=16 << 20)
        try:
            self.request("initialize", {"clientInfo": {"name": "tg_inbox", "version": "1"}})
            self.ws.send('{"method":"initialized"}')
        except Exception:
            self.ws.close()
            raise
        return self

    def __exit__(self, *exc):
        self.ws.close()

    def request(self, method, params):
        self.request_id += 1
        self.ws.send(json.dumps({"id": self.request_id, "method": method, "params": params}))
        deadline = time.monotonic() + 15
        while True:
            msg = json.loads(self.ws.recv(timeout=max(0, deadline - time.monotonic())))
            if msg.get("id") != self.request_id or "method" in msg:
                continue
            if "error" in msg:
                raise RuntimeError(f"Codex {method} ({msg['error'].get('code')})")
            return msg["result"]

    def threads(self):
        params = {"archived": False, "limit": 96, "sourceKinds": ["vscode", "cli", "exec", "appServer"],
                  "modelProviders": ["openai"], "useStateDbOnly": True, "sortKey": "updated_at"}
        data = self.request("thread/list", params)["data"]
        return [{"id": t["id"], "name": (t.get("name") or t.get("preview") or t["id"]).splitlines()[0][:100]}
                for t in data]
