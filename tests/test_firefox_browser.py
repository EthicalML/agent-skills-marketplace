"""Tests for the firefox-browser skill, against an in-process fake WebDriver BiDi server."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = (
    Path(__file__).resolve().parent.parent
    / "plugins/browser/skills/firefox-browser"
)
SPEC = importlib.util.spec_from_file_location("ffb", SKILL_DIR / "ffb.py")
assert SPEC and SPEC.loader
ffb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ffb)
bidi = ffb.firefox_bidi

PAGE_TEXT = "Example Domain\n\n\n\nThis domain is for use in examples."
LABELS = ["Sign in", "Sign up"]
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def remote(value):
    """A plain Python value as a BiDi RemoteValue."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "boolean", "value": value}
    if isinstance(value, int | float):
        return {"type": "number", "value": value}
    if isinstance(value, str):
        return {"type": "string", "value": value}
    if isinstance(value, list):
        return {"type": "array", "value": [remote(item) for item in value]}
    return {
        "type": "object",
        "value": [[key, remote(item)] for key, item in value.items()],
    }


def send_frame(conn, payload: bytes, opcode: int = 0x1) -> None:
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, length])
    elif length < 65536:
        header = bytes([0x80 | opcode, 126]) + struct.pack("!H", length)
    else:
        header = bytes([0x80 | opcode, 127]) + struct.pack("!Q", length)
    conn.sendall(header + payload)


class FakeFirefox:
    """Just enough of Firefox's BiDi endpoint: one session at a time, tabs, script.evaluate and input."""

    def __init__(self):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.lock = threading.Lock()
        self.active: str | None = None
        self.created = 0
        self.ended: list[str] = []
        self.calls: list[tuple[str, dict]] = []
        self.tabs = {"owner-tab": "https://mail.example.com/inbox"}
        self.created_tabs: list[str] = []
        self.click_url: str | None = None
        self.text = PAGE_TEXT
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        # On Linux close() alone leaves a socket blocked in accept() listening; shutdown() wakes it.
        try:
            self.server.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # macOS refuses shutdown() on a listening socket; close() is enough there
        self.server.close()

    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(conn,), daemon=True).start()

    def handle(self, conn):
        with conn:
            request = b""
            while b"\r\n\r\n" not in request:
                request += conn.recv(4096)
            lines = request.decode().split("\r\n")
            path = lines[0].split()[1]
            key = next(
                line.split(": ", 1)[1]
                for line in lines
                if line.lower().startswith("sec-websocket-key")
            )
            bound = (
                path.removeprefix("/session/") if path.startswith("/session/") else None
            )
            if bound is not None and bound != self.active:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                return
            accept = base64.b64encode(
                hashlib.sha1((key + GUID).encode()).digest()
            ).decode()
            conn.sendall(
                f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode()
            )
            while True:
                try:
                    message = json.loads(bidi.ws_recv(conn))
                except (bidi.BidiError, OSError):
                    return
                # A ping and an unrelated event before every reply: the client must answer one and skip the other.
                send_frame(conn, b"hi", 0x9)
                send_frame(
                    conn,
                    json.dumps(
                        {"type": "event", "method": "log.entryAdded", "params": {}}
                    ).encode(),
                )
                reply = {"type": "success", "id": message["id"]}
                try:
                    reply["result"] = self.dispatch(
                        message["method"], message["params"]
                    )
                except LookupError as error:
                    reply = {
                        "type": "error",
                        "id": message["id"],
                        "error": error.args[0],
                        "message": error.args[1],
                    }
                send_frame(conn, json.dumps(reply).encode())

    def key(self, context: str) -> str:
        """Like Firefox, context ids are new in every session: "<tab>@<session number>"."""
        tab, _, session = context.partition("@")
        if session != str(self.created) or tab not in self.tabs:
            raise LookupError(
                "no such frame", f"Browsing context with id {context} not found"
            )
        return tab

    def dispatch(self, method: str, params: dict) -> dict:
        with self.lock:
            # Calls are recorded with stable tab keys, so tests can compare them across sessions.
            params = dict(params)
            if "context" in params:
                params["context"] = self.key(params["context"])
            if "target" in params:
                params["target"] = {"context": self.key(params["target"]["context"])}
            self.calls.append((method, params))
            if method == "session.new":
                if self.active:
                    raise LookupError(
                        "session not created", "Maximum number of active sessions"
                    )
                self.created += 1
                self.active = f"session-{self.created}"
                return {"sessionId": self.active, "capabilities": {}}
            if method == "session.end":
                self.ended.append(str(self.active))
                self.active = None
                return {}
            if method == "browsingContext.getTree":
                contexts = [
                    {"context": f"{tab}@{self.created}", "url": url}
                    for tab, url in self.tabs.items()
                ]
                return {"contexts": contexts}
            if method == "browsingContext.create":
                tab = f"tab-{len(self.calls)}"
                self.tabs[tab] = "about:blank"
                self.created_tabs.append(tab)
                return {"context": f"{tab}@{self.created}"}
            if method == "browsingContext.navigate":
                self.tabs[params["context"]] = params["url"]
                return {"navigation": "nav-1", "url": params["url"]}
            if method == "browsingContext.close":
                del self.tabs[params["context"]]
                return {}
            if method == "browsingContext.captureScreenshot":
                return {"data": base64.b64encode(b"fake png").decode()}
            if method == "input.performActions":
                if self.click_url and params["actions"][0]["type"] == "pointer":
                    self.tabs[params["context"]] = (
                        self.click_url
                    )  # the click followed a link
                return {}
            if method == "script.evaluate":
                return {
                    "type": "success",
                    "result": remote(self.evaluate(params)),
                    "realm": "realm-1",
                }
        raise LookupError("unknown command", method)

    def evaluate(self, params: dict):
        expression, tab = params["expression"], params["target"]["context"]
        if "readyState" in expression:
            return {
                "readyState": "complete",
                "textLength": len(self.text),
                "lastLine": "",
                "visibility": "visible",
            }
        if "location.href" in expression:
            return {"url": self.tabs[tab], "title": "Example Domain"}
        if "getBoundingClientRect" in expression:
            return {"x": 40, "y": 25} if "#go" in expression else None
        if "RegExp" in expression:
            return LABELS
        if "innerText" in expression:
            return self.text
        return 2


class FirefoxBrowserTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeFirefox()
        self.addCleanup(self.fake.close)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.dir = Path(temporary.name)
        self.saved = self.dir / "bidi-session.json"
        for name, value in (
            ("HOME", self.dir),
            ("STATE_FILE", self.dir / "state.json"),
            ("SESSION_FILE", self.saved),
        ):
            patcher = mock.patch.object(ffb, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(
            os.environ,
            {"FIREFOX_BIDI_PORT": str(self.fake.port), "FIREFOX_BIDI_HOST": ""},
        )
        env.start()
        self.addCleanup(env.stop)
        sleep = mock.patch.object(ffb.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def run_ffb(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = ffb.main(list(args))
        return code, output.getvalue()

    def assert_no_session_left(self):
        self.assertIsNone(self.fake.active)
        self.assertEqual(
            self.fake.methods().count("session.new"),
            self.fake.methods().count("session.end"),
        )
        self.assertFalse(self.saved.exists())

    def test_attach_open_read_and_done_round_trip(self):
        self.assertEqual(
            self.run_ffb("attach"),
            (
                0,
                f"attached to Firefox on 127.0.0.1:{self.fake.port}; ffb.py open <url> opens a background tab\n",
            ),
        )
        self.assertEqual(
            self.run_ffb("open", "https://example.com/"),
            (0, "final URL: https://example.com/\ntitle: Example Domain\n"),
        )
        create = next(
            params
            for method, params in self.fake.calls
            if method == "browsingContext.create"
        )
        self.assertEqual(create, {"type": "tab", "background": True})
        self.assertEqual(
            json.loads(ffb.STATE_FILE.read_text()),
            {"tabs": [{"index": 1, "url": "https://example.com/"}], "current": 0},
        )
        self.assertEqual(
            self.run_ffb("text"),
            (0, "Example Domain\n\nThis domain is for use in examples.\n"),
        )
        self.assertEqual(self.run_ffb("labels", "sign"), (0, "Sign in\nSign up\n"))
        self.assertEqual(self.run_ffb("eval", "1 + 1"), (0, "2\n"))
        evaluated = {
            params["target"]["context"]
            for method, params in self.fake.calls
            if method == "script.evaluate"
        }
        self.assertEqual(evaluated, set(self.fake.created_tabs))
        self.assertEqual(len(self.fake.created_tabs), 1)
        self.assertEqual(self.run_ffb("done"), (0, ""))
        self.assertEqual(
            self.fake.tabs, {"owner-tab": "https://mail.example.com/inbox"}
        )
        self.assertFalse(ffb.STATE_FILE.exists())
        self.assert_no_session_left()

    def test_open_reuses_its_tab_and_new_adds_one_and_done_closes_only_those(self):
        self.run_ffb("open", "https://example.com/a")
        self.run_ffb("open", "https://example.com/b")
        self.run_ffb("open", "--new", "https://example.com/c")
        state = json.loads(ffb.STATE_FILE.read_text())
        self.assertEqual(
            state["tabs"],
            [
                {"index": 1, "url": "https://example.com/b"},
                {"index": 2, "url": "https://example.com/c"},
            ],
        )
        self.assertEqual(state["current"], 1)
        self.assertEqual(self.run_ffb("done"), (0, ""))
        closed = [
            params["context"]
            for method, params in self.fake.calls
            if method == "browsingContext.close"
        ]
        self.assertEqual(closed, self.fake.created_tabs)
        self.assertEqual(len(closed), 2)
        self.assertEqual(list(self.fake.tabs), ["owner-tab"])
        self.assert_no_session_left()

    def test_read_commands_never_touch_the_users_tabs(self):
        self.assertEqual(
            self.run_ffb("text"),
            (1, "no tab from this run; run ffb.py open <url> first\n"),
        )
        self.assertNotIn("script.evaluate", self.fake.methods())
        self.assert_no_session_left()

    def test_click_press_and_screenshot(self):
        self.run_ffb("open", "https://example.com/")
        self.assertEqual(self.run_ffb("click", "#go"), (0, ""))
        self.assertEqual(
            self.run_ffb("click", "#missing"), (1, "no element matches #missing\n")
        )
        self.assertEqual(self.run_ffb("press", "Enter"), (0, ""))
        actions = [
            params["actions"][0]["actions"]
            for method, params in self.fake.calls
            if method == "input.performActions"
        ]
        self.assertEqual(
            actions,
            [
                [
                    {"type": "pointerMove", "x": 40, "y": 25},
                    {"type": "pointerDown", "button": 0},
                    {"type": "pointerUp", "button": 0},
                ],
                [
                    {"type": "keyDown", "value": "\ue007"},
                    {"type": "keyUp", "value": "\ue007"},
                ],
            ],
        )
        target = self.dir / "shot.png"
        self.assertEqual(
            self.run_ffb("screenshot", str(target)), (0, f"{target.resolve()}\n")
        )
        self.assertEqual(target.read_bytes(), b"fake png")
        self.assert_no_session_left()

    def open_one(self, url: str = "https://example.com/") -> str:
        self.run_ffb("open", url)
        return self.fake.created_tabs[-1]

    def test_tab_found_by_url_when_its_position_moved(self):
        own = self.open_one()
        self.fake.tabs = {
            "new-owner-tab": "https://news.example.com/",
            **self.fake.tabs,
        }
        self.assertEqual(self.run_ffb("eval", "1 + 1"), (0, "2\n"))
        evaluated = [
            params["target"]["context"]
            for method, params in self.fake.calls
            if method == "script.evaluate"
        ]
        self.assertEqual(evaluated[-1], own)
        self.assertEqual(
            json.loads(ffb.STATE_FILE.read_text())["tabs"],
            [{"index": 2, "url": "https://example.com/"}],
        )

    def test_position_and_url_together_win_over_a_later_tab_with_the_same_url(self):
        own = self.open_one()
        self.fake.tabs["owner-same-url"] = "https://example.com/"
        self.assertEqual(self.run_ffb("done"), (0, ""))
        closed = [
            params["context"]
            for method, params in self.fake.calls
            if method == "browsingContext.close"
        ]
        self.assertEqual(closed, [own])
        self.assertEqual(
            self.fake.tabs,
            {
                "owner-tab": "https://mail.example.com/inbox",
                "owner-same-url": "https://example.com/",
            },
        )

    def test_refuses_when_the_url_changed_and_the_position_does_not_match(self):
        own = self.open_one()
        self.fake.tabs[own] = "https://example.com/elsewhere"
        self.assertEqual(self.run_ffb("text"), (1, bidi.LOST + "\n"))
        self.assertEqual(
            self.run_ffb("done"),
            (
                1,
                "could not identify 1 tab(s) this tool opened; left open, close them yourself\n",
            ),
        )
        self.assertNotIn("browsingContext.close", self.fake.methods())
        self.assertEqual(self.fake.tabs[own], "https://example.com/elsewhere")
        self.assertFalse(ffb.STATE_FILE.exists())
        self.assert_no_session_left()

    def test_refuses_when_the_position_moved_and_the_url_is_not_unique(self):
        own = self.open_one()
        self.fake.tabs = {"owner-same-url": "https://example.com/", **self.fake.tabs}
        self.assertEqual(self.run_ffb("text"), (1, bidi.LOST + "\n"))
        evaluated = [
            params["target"]["context"]
            for method, params in self.fake.calls
            if method == "script.evaluate"
        ]
        self.assertEqual(set(evaluated), {own})
        self.assertEqual(
            self.run_ffb("done"),
            (
                1,
                "could not identify 1 tab(s) this tool opened; left open, close them yourself\n",
            ),
        )
        self.assertNotIn("browsingContext.close", self.fake.methods())
        self.assertEqual(len(self.fake.tabs), 3)

    def test_a_click_that_navigates_keeps_the_tab_found(self):
        own = self.open_one()
        self.fake.click_url = "https://example.com/next"
        self.assertEqual(self.run_ffb("click", "#go"), (0, ""))
        self.assertEqual(self.run_ffb("eval", "1 + 1"), (0, "2\n"))
        evaluated = [
            params["target"]["context"]
            for method, params in self.fake.calls
            if method == "script.evaluate"
        ]
        self.assertEqual(evaluated[-1], own)
        self.assertEqual(self.run_ffb("done"), (0, ""))
        self.assertEqual(list(self.fake.tabs), ["owner-tab"])

    def test_find_tabs_rules(self):
        tabs = [("a", "https://x/"), ("b", "https://y/"), ("c", "https://x/")]
        self.assertEqual(
            bidi.find_tabs(tabs, [{"index": 2, "url": "https://x/"}]), ["c"]
        )
        self.assertEqual(
            bidi.find_tabs(tabs, [{"index": 0, "url": "https://y/"}]), ["b"]
        )
        self.assertEqual(
            bidi.find_tabs(tabs, [{"index": 1, "url": "https://x/"}]), [None]
        )
        self.assertEqual(
            bidi.find_tabs(tabs, [{"index": 9, "url": "https://z/"}]), [None]
        )
        self.assertEqual(
            bidi.find_tabs(
                tabs,
                [{"index": 1, "url": "https://y/"}, {"index": 5, "url": "https://y/"}],
            ),
            ["b", None],
        )

    def test_long_text_crosses_the_64k_frame_size_and_truncates(self):
        self.fake.text = "x" * 70000
        self.run_ffb("open", "https://example.com/")
        self.assertEqual(
            self.run_ffb("text", "--max", "5"),
            (0, "xxxxx\n[truncated: showing 5 of 70000 characters]\n"),
        )

    def test_bad_usage_exits_two_without_connecting(self):
        self.assertEqual(ffb.main(["snapshot"]), 2)
        self.assertEqual(ffb.main(["open"]), 2)
        self.assertEqual(self.fake.calls, [])

    def test_session_is_ended_when_the_work_raises(self):
        with self.assertRaises(RuntimeError), bidi.session(self.saved):
            self.assertEqual(json.loads(self.saved.read_text())["id"], "session-1")
            raise RuntimeError("boom")
        self.assert_no_session_left()

    def test_session_is_ended_on_sigterm_and_the_handler_is_restored(self):
        before = signal.getsignal(signal.SIGTERM)
        with self.assertRaises(SystemExit) as raised, bidi.session(self.saved):
            signal.raise_signal(signal.SIGTERM)
        self.assertEqual(raised.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assert_no_session_left()

    def test_session_is_ended_on_sigint(self):
        with self.assertRaises(KeyboardInterrupt), bidi.session(self.saved):
            signal.raise_signal(signal.SIGINT)
        self.assert_no_session_left()

    def test_a_session_held_by_someone_else_is_left_alone(self):
        self.fake.active = "someone-else"
        self.assertEqual(self.run_ffb("attach"), (1, bidi.BUSY + "\n"))
        self.assertEqual(self.fake.active, "someone-else")
        self.assertEqual(self.fake.ended, [])

    def test_a_saved_session_of_a_live_process_is_left_alone(self):
        self.fake.active = "session-live"
        self.saved.write_text(json.dumps({"id": "session-live", "pid": os.getppid()}))
        self.assertEqual(self.run_ffb("attach"), (1, bidi.BUSY + "\n"))
        self.assertEqual(self.fake.ended, [])

    def test_an_orphaned_own_session_is_ended_and_the_command_goes_on(self):
        dead = subprocess.run(
            [sys.executable, "-c", "import os; print(os.getpid())"],
            capture_output=True,
            text=True,
        )
        self.fake.active = "session-orphan"
        self.saved.write_text(
            json.dumps({"id": "session-orphan", "pid": int(dead.stdout)})
        )
        self.assertEqual(self.run_ffb("attach")[0], 0)
        self.assertEqual(self.fake.ended, ["session-orphan", "session-1"])
        self.assert_no_session_left()

    def test_non_loopback_host_is_refused_before_connecting(self):
        with mock.patch.dict(os.environ, {"FIREFOX_BIDI_HOST": "example.com"}):
            self.assertEqual(
                self.run_ffb("attach"),
                (
                    1,
                    "refusing non-loopback host example.com: FIREFOX_BIDI_HOST must be 127.0.0.1, localhost or ::1\n",
                ),
            )
        self.assertEqual(self.fake.calls, [])

    def test_nothing_listening_prints_how_to_start_firefox(self):
        self.fake.close()
        port = self.fake.port
        with mock.patch.object(bidi.sys, "platform", "linux"):
            self.assertEqual(
                self.run_ffb("attach"),
                (
                    1,
                    f"Firefox is not listening on 127.0.0.1:{port}; start Firefox with: firefox --marionette --remote-debugging-port {port}\n",
                ),
            )

    def test_done_after_firefox_was_closed_forgets_the_tabs(self):
        self.run_ffb("open", "https://example.com/")
        self.fake.close()
        self.assertEqual(self.run_ffb("done"), (0, ""))
        self.assertFalse(ffb.STATE_FILE.exists())

    def test_remote_values_become_plain_python(self):
        self.assertEqual(
            bidi.value(remote({"a": [1, "b", None, True]})), {"a": [1, "b", None, True]}
        )
        self.assertEqual(bidi.value({"type": "undefined"}), None)
        self.assertEqual(bidi.value({"type": "number", "value": "NaN"}), None)
        self.assertEqual(bidi.value({"type": "bigint", "value": "12"}), 12)
        self.assertEqual(bidi.value({"type": "node", "sharedId": "x"}), "[node]")


if __name__ == "__main__":
    unittest.main()
