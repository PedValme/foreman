"""Asking the person in Codex, where a hook cannot: Foreman's own MCP server opens Codex's dialog.

Codex's hooks answer yes or no and cannot ask. An MCP server can: ``elicitation/create`` draws a form in the terminal
or the app, and only the person at it answers. Seen on Codex CLI 0.180.0: the form is drawn with approvals on request
and with ``approvals_reviewer = "auto_review"``; with approvals off or full access Codex declines it, and ``codex exec``
cancels it. No mode accepts one that has a required field, so an accepted answer is the sound sign of a person that a
prompt is not (docs/rules.md, rule 24).

The plugin starts the server (``python3 -I adapters/hook.py codex-dialog``), one per session. The gate stays in the
command hooks: one that needs the person looks for its session's server and hands it the question over a local
socket. With no server there (hooks installed by hand, an older Codex, a server that died) nobody was asked, and the
hook refuses as it always did. How they find each other: a hook on the session's start and on each prompt calls the
server's ``session`` tool, and the server leaves its port and a token beside that session's state.

The model sees one tool, ``foreman_check``. The others are hidden from it (``visibility``), and all they could do is
put a question to the person.
"""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Optional

from . import core

ANSWER_SECONDS = 540.0  # under the ten minutes of the hook that waits
FIND_SECONDS = 3.0      # the first prompt's hook may run before the server knows the session
FIELD = "decision"
STATUS_URI = "ui://foreman/status"
_ENTRY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hook.py")


class Nobody(Exception):
    """There is no server to ask through: the question was not put to anybody."""


def _door(session: str) -> Optional[str]:
    from . import codex
    return core._session_file(codex.host({}, {}), session, ".door")


# ─── The hook's side ─────────────────────────────────────────────────────────

def _connect(session: str, seconds: float) -> tuple:
    path, until = _door(session), time.monotonic() + seconds
    while path:
        try:
            with open(path, encoding="utf-8") as fh:
                door = json.load(fh)
            return socket.create_connection(("127.0.0.1", int(door["port"])), 2), str(door["token"])
        except (OSError, ValueError, KeyError, TypeError):
            pass  # not there yet, or of a server that ended
        if time.monotonic() >= until:
            break
        time.sleep(0.1)
    raise Nobody()


def is_there(session: str, seconds: float = 0.0) -> bool:
    """Whether this session has a server to ask through."""
    try:
        conn, token = _connect(session, seconds)
        with conn:
            conn.sendall((json.dumps({"token": token}) + "\n").encode("utf-8"))
    except (Nobody, OSError):  # it ended meanwhile: never an error, which would let a refused call run
        return False
    return True


def ask(session: str, message: str, options: list) -> Optional[str]:
    """The value of the option the person picked (``[(value, label)]``), or None when they closed the form or Codex
    would not show it. Raises ``Nobody`` when there was no server to ask through."""
    conn, token = _connect(session, 0.0)
    with conn:
        conn.settimeout(ANSWER_SECONDS + 10)
        try:
            conn.sendall((json.dumps({"token": token, "message": message, "options": options}) + "\n").encode("utf-8"))
            with conn.makefile("r", encoding="utf-8") as fh:
                said = json.loads(fh.readline() or "null")
        except (OSError, ValueError):
            return None
    value = said.get("value") if isinstance(said, dict) else None
    return value if value in [v for v, _label in options] else None


# ─── The server ──────────────────────────────────────────────────────────────

def _tools() -> list:
    hidden = {"ui": {"visibility": ["app"]}}
    return [
        {"name": "foreman_check", "title": "Foreman's verdict",
         "description": "Foreman's verdict for the current branch of a git repository, as JSON: CLEAN, BLOCKED, INCOMPLETE or "
                        "NEEDS YOUR OK, with each reason's file, line and fix. It reads; it changes nothing.",
         "inputSchema": {"type": "object", "properties": {"path": {"type": "string", "description": "The repository's absolute path."}},
                         "required": ["path"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
        {"name": "session", "description": "Foreman's own: tells its server which session this is.", "_meta": hidden,
         "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
        {"name": "status", "title": "Foreman: what waits for you", "description": "Codex's status line with what waits for you.",
         "_meta": dict(hidden, **{"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": STATUS_URI}]}}),
         "inputSchema": {"type": "object", "properties": {}}},
    ]


def _inbox() -> dict:
    """Local files only, counted as every other view of Foreman counts them."""
    from foreman import panel_api, where
    return panel_api.count_up(where.seen())


def waiting() -> Optional[int]:
    box = _inbox()
    return None if box["problem"] else box["total"]


def news() -> Optional[tuple]:
    """(what a notice compares, how many wait in all), or None when that is not known."""
    box = _inbox()
    return None if box["problem"] else (box["news"], box["total"])


def status_line(state: dict, count: int, certain: bool = True, problem: Optional[str] = None) -> dict:
    """Codex's footer: a provider replaces the whole line, so the model and the folder stay in it."""
    def text(value, color=None):
        return {"type": "text", "props": {"color": color} if color else {}, "children": [value]}
    thread = state.get("thread") if isinstance(state.get("thread"), dict) else {}
    model = thread.get("model") if isinstance(thread.get("model"), dict) else {}
    cwd = thread["workspace"].get("cwd") if isinstance(thread.get("workspace"), dict) else None
    parts = [text(str(model.get("display_name") or "Codex"), "status-model")]
    if isinstance(cwd, str) and cwd:
        parts.append(text(os.path.basename(cwd.rstrip("/\\")) or cwd))
    if problem or count or not certain:
        label = "inbox unavailable" if problem else "%d waiting for you" % count if count else "inbox incomplete"
        parts.append({"type": "badge", "props": {"color": "warning"}, "children": ["Foreman: " + label]})
    return {"type": "row", "props": {"gap": 2, "rowGap": 0, "wrap": "wrap"}, "children": parts}


class Server:
    def __init__(self, stdin, stdout):
        self.stdin, self.stdout = stdin, stdout
        self.writing, self.asked, self.count = threading.Lock(), {}, 0
        self.can_ask, self.token, self.doors = False, secrets.token_hex(16), set()
        self.listening = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listening.bind(("127.0.0.1", 0))
        self.listening.listen(8)

    def send(self, message: dict) -> None:
        with self.writing:
            self.stdout.write(json.dumps(dict({"jsonrpc": "2.0"}, **message)) + "\n")
            self.stdout.flush()

    # the door
    def serve_hooks(self) -> None:
        while True:
            try:
                conn, _where = self.listening.accept()
            except OSError:
                return
            threading.Thread(target=self.answer_hook, args=(conn,), daemon=True).start()

    def answer_hook(self, conn) -> None:
        with conn:
            try:
                conn.settimeout(5)
                with conn.makefile("r", encoding="utf-8") as fh:
                    request = json.loads(fh.readline(262144) or "null")
                if not isinstance(request, dict) or not secrets.compare_digest(str(request.get("token")), self.token):
                    return
                if not isinstance(request.get("message"), str):
                    return  # only whether somebody is here
                value = self.elicit(request["message"], [(str(v), str(label)) for v, label in request.get("options") or []], conn)
                conn.sendall((json.dumps({"value": value}) + "\n").encode("utf-8"))
            except (OSError, ValueError, TypeError):
                return

    @staticmethod
    def _hung_up(conn) -> bool:
        """The hook that asked is gone (Codex stopped it): its answer would go nowhere."""
        try:
            conn.setblocking(False)
            return conn.recv(1, socket.MSG_PEEK) == b""
        except BlockingIOError:
            return False
        except OSError:
            return True
        finally:
            try:
                conn.settimeout(5)
            except OSError:
                pass

    def elicit(self, message: str, options: list, conn=None) -> Optional[str]:
        if not self.can_ask or not options:
            return None
        box = {"done": threading.Event(), "result": None}
        with self.writing:
            self.count += 1
            key = "foreman-%d" % self.count
            self.asked[key] = box
        # one required field: Codex accepts by itself, in full access, a form that asks for nothing
        field = {"type": "string", "title": "Your decision", "enum": [v for v, _l in options], "enumNames": [label for _v, label in options]}
        self.send({"id": key, "method": "elicitation/create", "params": {
            "mode": "form", "message": message,
            "requestedSchema": {"type": "object", "properties": {FIELD: field}, "required": [FIELD]}}})
        until = time.monotonic() + ANSWER_SECONDS
        while not box["done"].wait(0.5):
            if time.monotonic() >= until or (conn is not None and self._hung_up(conn)):
                # nobody waits for the answer any more: a form left open would take a yes that does nothing
                self.asked.pop(key, None)
                self.send({"method": "notifications/cancelled", "params": {"requestId": key, "reason": "Foreman stopped waiting"}})
                return None
        self.asked.pop(key, None)
        result = box["result"] if isinstance(box["result"], dict) else {}
        content = result.get("content") if isinstance(result.get("content"), dict) else {}
        return content.get(FIELD) if result.get("action") == "accept" and isinstance(content.get(FIELD), str) else None

    # Codex
    def meet(self, session: str) -> None:
        """Leaves the way here for this session's hooks. A subagent's hooks name its parent's session and it has a server of
        its own: the first one that still answers keeps the door, which is the one whose terminal the person looks at."""
        path = _door(session)
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as fh:
                door = json.load(fh)
            if door["token"] == self.token:
                return
            socket.create_connection(("127.0.0.1", int(door["port"])), 1).close()
            return
        except (OSError, ValueError, KeyError, TypeError):
            pass  # no door, or of a server that ended
        fresh = "%s.%d" % (path, os.getpid())
        with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump({"port": self.listening.getsockname()[1], "token": self.token}, fh)
        os.replace(fresh, path)
        self.doors.add(path)

    def check(self, path) -> dict:
        if not isinstance(path, str) or not os.path.isabs(path):  # its server does not know the session's folder
            return {"problem": "Give the repository's absolute path."}
        ran = subprocess.run([sys.executable, "-I", _ENTRY, "codex"], input=json.dumps({"event": "check", "path": path}),
                             capture_output=True, text=True, encoding="utf-8", timeout=90)
        return json.loads(ran.stdout) if ran.returncode == 0 else {"problem": ran.stderr.strip()[-300:] or "Foreman could not run."}

    def call(self, params: dict) -> dict:
        name, args = params.get("name"), params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if name == "session":
            if isinstance(args.get("id"), str) and args["id"]:
                self.meet(args["id"])
            return {"content": [{"type": "text", "text": "{}"}]}  # a hook's answer that says nothing
        if name == "foreman_check":
            said = self.check(args.get("path"))
            return {"content": [{"type": "text", "text": json.dumps(said)}], "isError": bool(said.get("problem") or said.get("refused"))}
        if name == "status":
            return {"content": [{"type": "text", "text": "Choose it in /statusline."}]}
        raise KeyError(name)

    def respond(self, method: str, params: dict):
        if method == "initialize":
            able = params.get("capabilities") if isinstance(params.get("capabilities"), dict) else {}
            self.can_ask = isinstance(able.get("elicitation"), dict)
            return {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "foreman", "version": "1"}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": _tools()}
        if method == "tools/call":
            return self.call(params)
        if method == "resources/list":
            return {"resources": [{"name": "status", "uri": STATUS_URI, "mimeType": "application/json"}]}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "resources/read" and params.get("uri") == STATUS_URI:
            state = (params.get("_meta") or {}).get("com.openai/codex-statusline-state")
            box = _inbox()
            tree = status_line(state if isinstance(state, dict) else {}, box["total"], box["certain"], box["problem"])
            return {"contents": [{"uri": STATUS_URI, "mimeType": "application/json", "text": json.dumps(tree)}]}
        raise KeyError(method)

    def handle(self, message: dict) -> None:
        reply: dict = {"id": message["id"]}
        params = message.get("params")
        try:
            reply["result"] = self.respond(message["method"], params if isinstance(params, dict) else {})
        except KeyError as e:
            reply["error"] = {"code": -32601, "message": "Foreman has no %s" % e}
        except Exception as e:  # one request's failure is its answer, never the server's end
            reply["error"] = {"code": -32603, "message": "%s: %s" % (type(e).__name__, e)}
        self.send(reply)

    def run(self) -> int:
        threading.Thread(target=self.serve_hooks, daemon=True).start()
        try:
            for raw in self.stdin:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict) or "id" not in message:
                    continue
                if isinstance(message.get("method"), str):
                    threading.Thread(target=self.handle, args=(message,), daemon=True).start()
                    continue
                box = self.asked.get(message["id"]) if isinstance(message["id"], str) else None
                if box is not None:
                    box["result"] = message.get("result")
                    box["done"].set()
        finally:  # Codex closed the session: nobody can be asked through here any more
            self.listening.close()
            for box in list(self.asked.values()):
                box["done"].set()
            for path in self.doors:
                try:
                    with open(path, encoding="utf-8") as fh:
                        mine = json.load(fh).get("token") == self.token
                    if mine:
                        os.unlink(path)
                except (OSError, ValueError, AttributeError):
                    pass
        return 0


def main() -> int:
    for stream in (sys.stdin, sys.stdout):
        stream.reconfigure(encoding="utf-8")
    return Server(sys.stdin, sys.stdout).run()
