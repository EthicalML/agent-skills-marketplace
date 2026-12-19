#!/usr/bin/env python3
"""Minimal WebDriver BiDi client for an already running Firefox, standard library only.

Firefox allows one BiDi session at a time, so every command opens a session, does its work and ends it, also on
exceptions and on SIGINT, SIGTERM and SIGHUP. Only loopback hosts are accepted.
"""

from __future__ import annotations

import base64
import contextlib
import itertools
import json
import os
import re
import signal
import socket
import struct
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
MAX_SESSIONS = "Maximum number of active sessions"
LOST = "lost track of the Firefox tab this tool opened (it moved or changed URL); it stays open, close it yourself"
BUSY = "another process holds the Firefox BiDi session (Firefox allows only one); try again when it is done"
KEYS = {
    "Enter": "\ue007",
    "Tab": "\ue004",
    "Escape": "\ue00c",
    "Backspace": "\ue003",
    "Delete": "\ue017",
    "Space": " ",
    "ArrowUp": "\ue013",
    "ArrowDown": "\ue015",
    "ArrowLeft": "\ue012",
    "ArrowRight": "\ue014",
    "PageUp": "\ue00e",
    "PageDown": "\ue00f",
    "Home": "\ue011",
    "End": "\ue010",
}
IDS = itertools.count(1)


class BidiError(Exception):
    """A BiDi error reply or a connection problem, with a message fit to print as is."""


class NotRunning(BidiError):
    """Nothing listens on the BiDi port."""


def start_hint(port: int) -> str:
    if sys.platform == "darwin":
        firefox = "/Applications/Firefox.app/Contents/MacOS/firefox"
    elif sys.platform == "win32":
        firefox = '"C:\\Program Files\\Mozilla Firefox\\firefox.exe"'
    else:
        firefox = "firefox"
    return f"start Firefox with: {firefox} --marionette --remote-debugging-port {port}"


def address(environ: Mapping[str, str] = os.environ) -> tuple[str, int]:
    """Host and port from FIREFOX_BIDI_HOST and FIREFOX_BIDI_PORT, default 127.0.0.1:9222, loopback only."""
    host = environ.get("FIREFOX_BIDI_HOST") or "127.0.0.1"
    if host not in LOOPBACK:
        raise BidiError(f"refusing non-loopback host {host}: FIREFOX_BIDI_HOST must be 127.0.0.1, localhost or ::1")
    try:
        port = int(environ.get("FIREFOX_BIDI_PORT") or 9222)
    except ValueError:
        raise BidiError("FIREFOX_BIDI_PORT must be a number") from None
    return host, port


def ws_connect(host: str, port: int, path: str = "/session", timeout: float = 10) -> socket.socket:
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as error:
        raise NotRunning(f"Firefox is not listening on {host}:{port}; {start_hint(port)}") from error
    key = base64.b64encode(os.urandom(16)).decode()
    host_header = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    request = (
        f"GET {path} HTTP/1.1\r\nHost: {host_header}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    try:
        sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
    except OSError as error:
        sock.close()
        raise BidiError(f"no websocket handshake from {host}:{port}: {error}") from error
    status = response.split(b"\r\n", 1)[0].decode(errors="replace")
    if status.split()[1:2] != ["101"]:
        sock.close()
        raise BidiError(f"Firefox refused the BiDi websocket {path} on {host}:{port}: {status or 'no answer'}")
    return sock


def ws_send(sock: socket.socket, payload: bytes, opcode: int = 0x1) -> None:
    """One masked client frame (text by default)."""
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, 0x80 | length])
    elif length < 65536:
        header = bytes([0x80 | opcode, 0x80 | 126]) + struct.pack("!H", length)
    else:
        header = bytes([0x80 | opcode, 0x80 | 127]) + struct.pack("!Q", length)
    mask = os.urandom(4)
    masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    sock.sendall(header + mask + masked)


def read_exact(sock: socket.socket, count: int) -> bytes:
    data = bytearray()
    while len(data) < count:
        chunk = sock.recv(min(count - len(data), 1 << 20))
        if not chunk:
            raise BidiError("Firefox closed the BiDi connection")
        data += chunk
    return bytes(data)


def ws_recv(sock: socket.socket) -> str:
    """The next text message; answers pings and joins fragments."""
    message = bytearray()
    while True:
        first, second = read_exact(sock, 2)
        opcode, length = first & 0x0F, second & 0x7F
        if length == 126:
            length = struct.unpack("!H", read_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", read_exact(sock, 8))[0]
        mask = read_exact(sock, 4) if second & 0x80 else b""
        payload = read_exact(sock, length)
        if mask:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        if opcode == 0x8:
            raise BidiError("Firefox closed the BiDi connection")
        if opcode == 0x9:
            ws_send(sock, payload, 0xA)
            continue
        if opcode == 0xA:
            continue
        message += payload
        if first & 0x80:
            return message.decode()


def call(sock: socket.socket, method: str, params: dict | None = None, timeout: float = 30) -> dict:
    """Send one command and return its result; events and other replies are skipped."""
    request_id = next(IDS)
    sock.settimeout(timeout)
    try:
        ws_send(sock, json.dumps({"id": request_id, "method": method, "params": params or {}}).encode())
        while True:
            reply = json.loads(ws_recv(sock))
            if reply.get("id") != request_id:
                continue
            if reply.get("type") == "error":
                raise BidiError(f"{method} failed: {reply.get('error')}: {reply.get('message')}")
            return reply.get("result") or {}
    except TimeoutError:
        raise BidiError(f"{method} got no answer within {timeout:g} seconds") from None
    except OSError as error:
        raise BidiError(f"{method} failed: {error}") from error


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        return True  # os.kill(pid, 0) would interrupt the process on Windows; never end a session there
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def end_saved_session(host: str, port: int, saved: Path) -> bool:
    """End a session this tool started earlier and left open (its process died), by its saved id."""
    try:
        record = json.loads(saved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    session_id, pid = record.get("id"), record.get("pid")
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9A-Za-z{}-]+", session_id):
        return False
    if isinstance(pid, int) and pid != os.getpid() and pid_alive(pid):
        return False
    try:
        sock = ws_connect(host, port, f"/session/{session_id}", timeout=5)
    except BidiError:
        saved.unlink(missing_ok=True)  # that session is gone already
        return False
    try:
        call(sock, "session.end", timeout=3)
    except BidiError:
        pass  # Firefox may close the socket as the session ends; the retried session.new tells
    finally:
        sock.close()
    saved.unlink(missing_ok=True)
    return True


def new_session(host: str, port: int, saved: Path) -> tuple[socket.socket, str]:
    sock = ws_connect(host, port)
    try:
        result = call(sock, "session.new", {"capabilities": {}})
    except BidiError as error:
        sock.close()
        if MAX_SESSIONS not in str(error):
            raise
        if not end_saved_session(host, port, saved):
            raise BidiError(BUSY) from None
        sock = ws_connect(host, port)
        try:
            result = call(sock, "session.new", {"capabilities": {}})
        except BidiError as again:
            sock.close()
            raise BidiError(BUSY if MAX_SESSIONS in str(again) else str(again)) from None
    session_id = str(result.get("sessionId", ""))
    saved.write_text(json.dumps({"id": session_id, "pid": os.getpid()}) + "\n", encoding="utf-8")
    with contextlib.suppress(OSError):
        saved.chmod(0o600)
    return sock, session_id


def end_session(sock: socket.socket, session_id: str, saved: Path) -> None:
    ended = False
    try:
        call(sock, "session.end", timeout=3)
        ended = True
    except BidiError:
        pass
    finally:
        with contextlib.suppress(OSError):
            ws_send(sock, struct.pack("!H", 1000), 0x8)
        sock.close()
    # Keep the saved id when session.end failed, so the next run can end that session.
    if ended:
        with contextlib.suppress(OSError, ValueError):
            if json.loads(saved.read_text(encoding="utf-8")).get("id") == session_id:
                saved.unlink()


def exit_on_signal(signum: int, _frame: object) -> None:
    raise SystemExit(128 + signum)


@contextlib.contextmanager
def session(saved: Path, environ: Mapping[str, str] = os.environ) -> Iterator[socket.socket]:
    """One BiDi session for the length of the block, always ended, also on SIGTERM and SIGHUP."""
    host, port = address(environ)
    signals = [signal.SIGTERM] + ([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])
    previous = {signum: signal.signal(signum, exit_on_signal) for signum in signals}
    try:
        sock, session_id = new_session(host, port, saved)
        try:
            yield sock
        finally:
            end_session(sock, session_id, saved)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def value(remote: dict) -> object:
    """A BiDi RemoteValue as plain Python (JSON-like)."""
    kind, raw = remote.get("type"), remote.get("value")
    if kind in ("string", "boolean"):
        return raw
    if kind == "number":
        return raw if not isinstance(raw, str) else (0 if raw == "-0" else None)
    if kind == "bigint":
        return int(raw)
    if kind in ("undefined", "null"):
        return None
    if kind in ("array", "set", "nodelist", "htmlcollection"):
        return [value(item) for item in raw or []]
    if kind in ("object", "map"):
        return {(key if isinstance(key, str) else str(value(key))): value(item) for key, item in raw or []}
    if kind == "date":
        return raw
    return f"[{kind}]"


def evaluate(sock: socket.socket, context: str, expression: str, timeout: float = 30) -> object:
    params = {
        "expression": expression,
        "target": {"context": context},
        "awaitPromise": True,
        "resultOwnership": "none",
        "serializationOptions": {"maxObjectDepth": 20},
    }
    result = call(sock, "script.evaluate", params, timeout)
    if result.get("type") == "exception":
        details = result.get("exceptionDetails") or {}
        raise BidiError(f"script error: {details.get('text') or 'exception'}")
    return value(result.get("result") or {})


def tab_list(sock: socket.socket) -> list[tuple[str, str]]:
    """Every top-level tab in order: (context id, URL)."""
    tree = call(sock, "browsingContext.getTree", {"maxDepth": 0})
    return [(context["context"], context.get("url", "")) for context in tree.get("contexts", [])]


# Firefox hands out new context ids in every session, so a tab is remembered between commands by its URL and its
# position in the tab list, and found again only when that is unambiguous.
def find_tabs(tabs: list[tuple[str, str]], records: list[dict]) -> list[str | None]:
    """The context id for each record: the tab at the saved position with the saved URL, else the only tab with that
    URL, else None (lost: never guess)."""
    found: list[str | None] = []
    for record in records:
        index, url = record.get("index"), record.get("url")
        tab = None
        if isinstance(index, int) and 0 <= index < len(tabs) and tabs[index][1] == url:
            tab = tabs[index][0]
        else:
            matches = [context for context, tab_url in tabs if tab_url == url]
            tab = matches[0] if len(matches) == 1 else None
        found.append(tab if tab not in found else None)
    return found


def remember_tabs(tabs: list[tuple[str, str]], ids: list[str | None], records: list[dict]) -> list[dict]:
    """New records for the tabs found this session; a lost tab keeps its old record."""
    positions = {context: {"index": index, "url": url} for index, (context, url) in enumerate(tabs)}
    return [positions.get(tab, record) if tab else record for tab, record in zip(ids, records, strict=True)]


def new_tab(sock: socket.socket) -> str:
    """A new tab in the background, so it does not steal focus."""
    return str(call(sock, "browsingContext.create", {"type": "tab", "background": True})["context"])


def navigate(sock: socket.socket, context: str, url: str, timeout: float = 60) -> None:
    call(sock, "browsingContext.navigate", {"context": context, "url": url, "wait": "interactive"}, timeout)


def close_tab(sock: socket.socket, context: str) -> None:
    call(sock, "browsingContext.close", {"context": context})


def screenshot(sock: socket.socket, context: str) -> bytes:
    return base64.b64decode(call(sock, "browsingContext.captureScreenshot", {"context": context})["data"])


def click_at(sock: socket.socket, context: str, x: int, y: int) -> None:
    pointer = {"type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"}}
    steps = [{"type": "pointerMove", "x": x, "y": y}, {"type": "pointerDown", "button": 0}]
    steps.append({"type": "pointerUp", "button": 0})
    call(sock, "input.performActions", {"context": context, "actions": [{**pointer, "actions": steps}]})


def press(sock: socket.socket, context: str, key: str) -> None:
    code = KEYS.get(key, key)
    if len(code) != 1:
        raise BidiError(f"unknown key {key}: use one character or one of {', '.join(KEYS)}")
    steps = [{"type": "keyDown", "value": code}, {"type": "keyUp", "value": code}]
    call(
        sock, "input.performActions", {"context": context, "actions": [{"type": "key", "id": "keys", "actions": steps}]}
    )
