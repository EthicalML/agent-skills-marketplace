#!/usr/bin/env python3
"""Read and drive the user's running Firefox over WebDriver BiDi, in pure Python.

Every command opens Firefox's single BiDi session, does its work and ends the session before it exits. The tool works
only in background tabs it opened itself; `done` closes those and nothing else.

usage: ffb.py attach | open [--new] <url> | wait | text [css] [--max N] | labels <regex> | eval <js>
              | screenshot [path] | click <css> | press <key> | done
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import firefox_bidi

# Shared with the chrome-browser skill; FFB_HOME overrides it.
HOME = Path(os.environ.get("FFB_HOME") or Path.home() / ".config/agent-skills/browser")
STATE_FILE = HOME / "ffb-state.json"
SESSION_FILE = HOME / "firefox-bidi-session.json"
POLL_EXPRESSION = "(() => { const text = document.body?.innerText || ''; const lines = text.split(/\\n/).map(s => s.trim()).filter(Boolean); return {readyState: document.readyState, textLength: text.length, lastLine: lines.at(-1) || '', visibility: document.visibilityState}; })()"
PAGE_EXPRESSION = "({url: location.href, title: document.title})"
TEXT_EXPRESSION = "(() => {{ const selector = {selector}; const el = selector ? document.querySelector(selector) : document.querySelector('main') || document.body; return el?.innerText || ''; }})()"
LABELS_EXPRESSION = "(() => {{ const re = new RegExp({pattern}, 'i'); const seen = new Set(); const out = []; for (const el of document.querySelectorAll('button, a, [role=button], [role=link], [role=option]')) {{ const raw = el.hasAttribute('aria-label') ? el.getAttribute('aria-label') : el.innerText; const name = (raw || '').replace(/\\s+/g, ' ').trim(); if (name && re.test(name) && !seen.has(name)) {{ seen.add(name); out.push(name); if (out.length === 200) break; }} re.lastIndex = 0; }} return out; }})()"
CLICK_EXPRESSION = "(() => {{ const el = document.querySelector({selector}); if (!el) return null; el.scrollIntoView({{block: 'center', inline: 'center'}}); const r = el.getBoundingClientRect(); return {{x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)}}; }})()"
USAGE = "usage: ffb.py attach | open [--new] <url> | wait | text [css] [--max N] | labels <regex> | eval <js> | screenshot [path] | click <css> | press <key> | done"


def load_state() -> dict:
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"tabs": [], "current": None}
    return state if isinstance(state, dict) else {"tabs": [], "current": None}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state) + "\n", encoding="utf-8")
    STATE_FILE.chmod(0o600)


def settle(sock, tab: str) -> None:
    """Wait until the page is complete, its text length is stable across two polls and it shows no Loading line."""
    started, timeout, previous = time.monotonic(), 15, None
    while time.monotonic() < started + timeout:
        try:
            page = firefox_bidi.evaluate(sock, tab, POLL_EXPRESSION, timeout=5)
        except firefox_bidi.BidiError:
            page = None
        if isinstance(page, dict):
            timeout = 40 if page.get("visibility") == "hidden" else 15
            loading = page.get("lastLine") in {"Loading…", "Loading..."}
            if (
                page.get("readyState") == "complete"
                and page.get("textLength") == previous
                and not loading
            ):
                return
            previous = page.get("textLength")
        time.sleep(0.5)
    print(f"page did not settle within {timeout} seconds; continuing")


def command_open(sock, ids: list, state: dict, url: str, force_new: bool) -> int:
    current = state.get("current")
    tab = ids[current] if isinstance(current, int) and 0 <= current < len(ids) else None
    if force_new or tab is None:
        tab = firefox_bidi.new_tab(sock)
        # Recorded before navigating, so done can close the tab even if the navigation fails.
        ids.append(tab)
        state["tabs"].append({"index": -1, "url": ""})
        state["current"] = len(ids) - 1
    firefox_bidi.navigate(sock, tab, url)
    settle(sock, tab)
    page = firefox_bidi.evaluate(sock, tab, PAGE_EXPRESSION)
    print(f"final URL: {page['url']}")
    print(f"title: {page['title']}")
    return 0


def command_text(sock, tab: str, args: list[str]) -> int:
    maximum, selector = 8000, None
    while args:
        if args[0] == "--max" and len(args) > 1 and args[1].isdigit():
            maximum, args = int(args[1]), args[2:]
        elif selector is None and args[0] != "--max":
            selector, args = args[0], args[1:]
        else:
            print("usage: ffb.py text [css] [--max N]", file=sys.stderr)
            return 2
    expression = TEXT_EXPRESSION.format(selector=json.dumps(selector))
    text = str(firefox_bidi.evaluate(sock, tab, expression) or "")
    if not text:
        settle(sock, tab)
        text = str(firefox_bidi.evaluate(sock, tab, expression) or "")
    text = re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text)
    if len(text) > maximum:
        print(text[:maximum])
        print(f"[truncated: showing {maximum} of {len(text)} characters]")
    else:
        print(text)
    return 0


def command_in_tab(sock, ids: list, state: dict, command: str, rest: list[str]) -> int:
    current = state.get("current")
    if not isinstance(current, int) or not 0 <= current < len(ids):
        print("no tab from this run; run ffb.py open <url> first")
        return 1
    tab = ids[current]
    if tab is None:
        print(firefox_bidi.LOST)
        return 1
    if command == "wait":
        settle(sock, tab)
    elif command == "text":
        return command_text(sock, tab, rest)
    elif command == "labels":
        for label in (
            firefox_bidi.evaluate(
                sock, tab, LABELS_EXPRESSION.format(pattern=json.dumps(rest[0]))
            )
            or []
        ):
            print(label)
    elif command == "eval":
        print(json.dumps(firefox_bidi.evaluate(sock, tab, rest[0]), ensure_ascii=False))
    elif command == "screenshot":
        target = (
            Path(rest[0])
            if rest
            else HOME / time.strftime("screenshot-%Y%m%d-%H%M%S.png")
        )
        target.write_bytes(firefox_bidi.screenshot(sock, tab))
        print(target.resolve())
    elif command == "click":
        point = firefox_bidi.evaluate(
            sock, tab, CLICK_EXPRESSION.format(selector=json.dumps(rest[0]))
        )
        if not isinstance(point, dict):
            print(f"no element matches {rest[0]}")
            return 1
        firefox_bidi.click_at(sock, tab, int(point["x"]), int(point["y"]))
    elif command == "press":
        firefox_bidi.press(sock, tab, rest[0])
    if command in {"click", "press"}:
        # A click or key may start a navigation. Let it begin and settle, so the tab is remembered by its new URL.
        time.sleep(1)
        settle(sock, tab)
    return 0


def command_done(sock, ids: list) -> int:
    """Close only the tabs this tool opened and can still identify with certainty."""
    for tab in ids:
        if tab:
            firefox_bidi.close_tab(sock, tab)
    if ids.count(None):
        print(
            f"could not identify {ids.count(None)} tab(s) this tool opened; left open, close them yourself"
        )
        return 1
    return 0


def valid(command: str, rest: list[str]) -> bool:
    if command in {"attach", "wait", "done"}:
        return not rest
    if command == "open":
        return len(rest) == 1 or (len(rest) == 2 and rest[0] == "--new")
    if command in {"labels", "eval", "click", "press"}:
        return len(rest) == 1
    if command == "screenshot":
        return len(rest) <= 1
    return command == "text"


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command, rest = (args[0], args[1:]) if args else ("", [])
    if not valid(command, rest):
        print(USAGE, file=sys.stderr)
        return 2
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = load_state()
    try:
        with firefox_bidi.session(SESSION_FILE) as sock:
            if command == "attach":
                host, port = firefox_bidi.address()
                print(
                    f"attached to Firefox on {host}:{port}; ffb.py open <url> opens a background tab"
                )
                return 0
            records = state.setdefault("tabs", [])
            ids = firefox_bidi.find_tabs(firefox_bidi.tab_list(sock), records)
            if command == "done":
                result = command_done(sock, ids)
                STATE_FILE.unlink(missing_ok=True)
                return result
            try:
                if command == "open":
                    return command_open(sock, ids, state, rest[-1], len(rest) == 2)
                return command_in_tab(sock, ids, state, command, rest)
            finally:
                # Firefox gives tabs new ids in every session: remember them by URL and position instead.
                try:
                    state["tabs"] = firefox_bidi.remember_tabs(
                        firefox_bidi.tab_list(sock), ids, records
                    )
                except firefox_bidi.BidiError:
                    pass
                save_state(state)
    except firefox_bidi.NotRunning as error:
        if command == "done":
            # Firefox is closed, so the tabs this tool opened are gone too.
            STATE_FILE.unlink(missing_ok=True)
            return 0
        print(error)
        return 1
    except firefox_bidi.BidiError as error:
        print(error)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
