#!/usr/bin/env python3
"""Small, safe wrapper around playwright-cli for the chrome-browser skill."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import MutableMapping
from pathlib import Path
from urllib.parse import urlparse

SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "tcsh", "env", "nohup", "timeout"}


def agent_session() -> str:
    """One playwright-cli session per agent: PWB_SESSION, else named after the nearest non-shell ancestor process."""
    # Only plain names: the session name ends up in file paths under CONFIG_DIR.
    if re.fullmatch(r"[A-Za-z0-9_-]+", os.environ.get("PWB_SESSION", "")):
        return os.environ["PWB_SESSION"]
    pid = os.getppid()
    try:
        while pid > 1:
            listed = subprocess.run(
                ["ps", "-o", "ppid=,comm=", "-p", str(pid)], text=True, capture_output=True, timeout=2, check=False
            )
            parent, _, command = listed.stdout.strip().partition(" ")
            name = Path(command.strip()).name.lstrip("-")
            if not name or not parent.isdigit():
                break
            if name not in SHELLS and not name.startswith("python"):
                return f"pwb-{pid}"
            pid = int(parent)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "pwb"


SESSION = agent_session()
# Shared with the firefox-browser skill.
CONFIG_DIR = Path.home() / ".config/agent-skills/browser"
STATE_FILE = CONFIG_DIR / f"{SESSION}.state.json"
COOKIES_FILE = CONFIG_DIR / f"{SESSION}.cookies.json"
COOKIE_SESSION = f"{SESSION}-cookies"
NOTES_DIR = Path(__file__).resolve().parent / "docs/sites"
# KEY=value lines for tool shells that skip ~/.zshenv.
ENV_FILES = (CONFIG_DIR / "env",)
ENV_KEYS = ("PLAYWRIGHT_MCP_EXTENSION_TOKEN",)
MAC_CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
INSTALL_HINT = "playwright-cli not found; run npm install -g @playwright/cli@latest"
FRONT_HINT = "tab is hidden; run pwb front first"
if sys.platform == "win32":
    FFMPEG_HINT = "install ffmpeg for mp4/gif (pixi global install ffmpeg, then open a new terminal)"
    GIFSKI_HINT = "install gifski for the gif (pixi global install gifski, then open a new terminal)"
else:
    FFMPEG_HINT = "install ffmpeg for mp4/gif (brew install ffmpeg)"
    GIFSKI_HINT = "install gifski for the gif (brew install gifski)"


def load_env(
    files: tuple[Path, ...] = ENV_FILES, environ: MutableMapping[str, str] = os.environ, chrome: Path = MAC_CHROME
) -> None:
    """Fill unset ENV_KEYS from the env files, and on macOS point playwright-cli at Chrome itself."""
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            key, sep, value = line.strip().removeprefix("export ").partition("=")
            if sep and key in ENV_KEYS and not environ.get(key):
                environ[key] = value.strip().strip("'\"")
    # Tool shells cannot read Chrome's profile folder on macOS, so playwright-cli says "Playwright Extension not
    # found" although it is installed. Chrome's own path skips that lookup; the extension still runs in that Chrome.
    if sys.platform == "darwin" and not environ.get("PLAYWRIGHT_MCP_EXECUTABLE_PATH") and chrome.exists():
        environ["PLAYWRIGHT_MCP_EXECUTABLE_PATH"] = str(chrome)


def resolve_command(name: str) -> str:
    # On Windows npm installs playwright-cli as a .cmd shim, which CreateProcess only finds through its full path.
    return shutil.which(name) or name


def redact_tokens(text: str) -> str:
    return re.sub(r"token=[^)&\s]*", "token=REDACTED", text)


def rewrite_artifact_paths(text: str, config_dir: Path = CONFIG_DIR) -> str:
    absolute = (config_dir / ".playwright-cli").as_posix() + "/"
    return re.sub(r"(?<![\w./\\-])\.playwright-cli[/\\]", lambda _match: absolute, text)


def clean_output(text: str, config_dir: Path = CONFIG_DIR) -> str:
    return rewrite_artifact_paths(redact_tokens(text), config_dir)


def find_site_note(url: str, notes_dir: Path = NOTES_DIR) -> Path | None:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    labels = host.split(".")
    while len(labels) >= 2:
        candidate = notes_dir / f"{'.'.join(labels)}.md"
        if candidate.is_file():
            return candidate.resolve()
        labels = labels[1:]
    return None


def parse_tab_list(output: str) -> list[dict[str, object]]:
    tabs = []
    pattern = re.compile(r"^- (\d+):( \(current\))? \[(.*)\]\((.*)\)(?: \[crashed\])?$")
    for line in output.splitlines():
        match = pattern.match(line)
        if match:
            tabs.append(
                {
                    "index": int(match.group(1)),
                    "current": bool(match.group(2)),
                    "title": match.group(3),
                    "url": match.group(4),
                }
            )
    return tabs


def is_connect_page(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "chrome-extension" and "token=" in parsed.query


def tabs_to_close(tabs: list[dict[str, object]], initial_urls: list[str]) -> list[int]:
    keep = Counter(url for url in initial_urls if not is_connect_page(url))
    close = []
    for tab in tabs:
        url = str(tab["url"])
        if not is_connect_page(url) and keep[url]:
            keep[url] -= 1
        else:
            close.append(int(tab["index"]))
    return sorted(close, reverse=True)


def open_command(
    tabs: list[dict[str, object]], initial_urls: list[str], url: str, force_new: bool = False
) -> list[str]:
    current = next((tab for tab in tabs if tab.get("current")), None)
    if not force_new and current:
        current_url = str(current["url"])
        shared_urls = [initial_url for initial_url in initial_urls if not is_connect_page(initial_url)]
        if is_connect_page(current_url) or current_url not in shared_urls:
            return ["goto", url]
    return ["tab-new", url]


def settle_timeout(visibility: str) -> int:
    return 40 if visibility == "hidden" else 15


def default_scroll_duration(px: float) -> float:
    return abs(px) / 0.5


def video_paths(output: str, config_dir: Path | None = None) -> list[Path]:
    config_dir = CONFIG_DIR if config_dir is None else config_dir
    paths = []
    for value in re.findall(r"^- \[Video\]\((.+)\)$", output, re.MULTILINE):
        path = Path(value)
        paths.append(path if path.is_absolute() else (config_dir / path).resolve())
    return paths


def keep_largest_video(output: str, config_dir: Path | None = None) -> Path:
    paths = [path for path in video_paths(output, config_dir) if path.is_file()]
    if not paths:
        raise FileNotFoundError("video-stop did not produce a video")
    largest = max(paths, key=lambda path: path.stat().st_size)
    for path in paths:
        if path != largest:
            path.unlink()
    return largest


def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    CONFIG_DIR.chmod(0o700)


CMD_SPECIAL = set('&|<>^%!"()\r\n')


def cli_command() -> list[str]:
    path = resolve_command("playwright-cli")
    if sys.platform != "win32" or not path.lower().endswith((".cmd", ".bat")):
        return [path]
    # A .cmd runs through cmd.exe, which splits arguments at & | < > ^ (URLs, regexes).
    # Run the script npm's shim points at with node directly, so arguments arrive unchanged.
    shim = Path(path)
    try:
        match = re.search(r'"%~?dp0%?\\([^"]+)"\s*%\*', shim.read_text(errors="replace"))
    except OSError:
        match = None
    node = shim.parent / "node.exe"
    node_path = str(node) if node.is_file() else shutil.which("node")
    if match and node_path:
        return [node_path, os.path.join(shim.parent, match.group(1))]
    return [path]


def run_cli(args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    command = cli_command()
    if (
        sys.platform == "win32"
        and command[0].lower().endswith((".cmd", ".bat"))
        and any(CMD_SPECIAL & set(a) for a in args)
    ):
        # Unrecognised shim: cmd.exe would split or rewrite these arguments, so refuse rather than run something else.
        message = f'cannot pass & | < > ^ % ! " ( ) or newlines through {command[0]}; reinstall with npm install -g @playwright/cli@latest\n'
        return subprocess.CompletedProcess(command, 2, stdout="", stderr=message)
    return subprocess.run(
        [*command, *args], cwd=CONFIG_DIR, text=True, capture_output=True, timeout=timeout, check=False
    )


def emit(result: subprocess.CompletedProcess[str]) -> None:
    if result.stdout:
        print(clean_output(result.stdout), end="")
    if result.stderr:
        print(clean_output(result.stderr), end="", file=sys.stderr)


def session_exists(output: str) -> bool:
    return bool(re.search(rf"^- {re.escape(SESSION)}:$", output, re.MULTILINE))


def session_cli(args: list[str], raw: bool = False, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    prefix = ["--raw"] if raw else []
    return run_cli([*prefix, f"-s={SESSION}", *args], timeout=timeout)


def json_value(result: subprocess.CompletedProcess[str]):
    if result.returncode:
        emit(result)
        raise SystemExit(result.returncode)
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        emit(result)
        raise SystemExit(result.returncode or 1) from None


def list_tabs() -> list[dict[str, object]]:
    result = session_cli(["tab-list"])
    if result.returncode:
        emit(result)
        raise SystemExit(result.returncode)
    return parse_tab_list(result.stdout)


def load_state() -> dict[str, object]:
    if not STATE_FILE.exists():
        return {}
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return state if isinstance(state, dict) else {}
    except json.JSONDecodeError:
        return {}


def save_state(state: dict[str, object]) -> None:
    STATE_FILE.write_text(json.dumps(state) + "\n", encoding="utf-8")
    STATE_FILE.chmod(0o600)


def save_initial_tabs(tabs: list[dict[str, object]]) -> None:
    save_state({"initial_urls": [tab["url"] for tab in tabs]})


def command_attach() -> int:
    listed = run_cli(["list"])
    if listed.returncode:
        emit(listed)
        return listed.returncode
    if session_exists(listed.stdout):
        print(f"reusing playwright-cli session {SESSION}")
        if not STATE_FILE.exists():
            save_initial_tabs(list_tabs())
        return 0
    if not os.environ.get("PLAYWRIGHT_MCP_EXTENSION_TOKEN"):
        print("warning: PLAYWRIGHT_MCP_EXTENSION_TOKEN is unset; Chrome will show a tab picker")
    try:
        attached = run_cli(["attach", "--extension=chrome", f"--session={SESSION}"], timeout=60)
    except subprocess.TimeoutExpired:
        print("the Playwright extension did not answer within 60 seconds")
        return 1
    emit(attached)
    if attached.returncode:
        return attached.returncode
    save_initial_tabs(list_tabs())
    return 0


def export_cookies() -> bool:
    """Copy the user's Chrome cookies to COOKIES_FILE through a short extension session."""
    try:
        attached = run_cli(["attach", "--extension=chrome", f"--session={COOKIE_SESSION}"], timeout=60)
    except subprocess.TimeoutExpired:
        return False
    if attached.returncode:
        return False
    saved = run_cli([f"-s={COOKIE_SESSION}", "state-save", str(COOKIES_FILE)])
    # The connect tab is the session's only tab, so closing it ends the session.
    run_cli([f"-s={COOKIE_SESSION}", "tab-close", "0"])
    if saved.returncode or not COOKIES_FILE.is_file():
        return False
    COOKIES_FILE.chmod(0o600)
    return True


def command_launch(headed: bool) -> int:
    listed = run_cli(["list"])
    if listed.returncode:
        emit(listed)
        return listed.returncode
    if session_exists(listed.stdout):
        print("a pwb session is already running; run pwb done first")
        return 1
    cookies = export_cookies()
    if not cookies:
        print("could not copy cookies from Chrome; the browser starts logged out")
    opened = session_cli(["open", "--browser=chrome", *(["--headed"] if headed else [])])
    if opened.returncode:
        emit(opened)
        COOKIES_FILE.unlink(missing_ok=True)
        return opened.returncode
    if COOKIES_FILE.is_file():
        loaded = session_cli(["state-load", str(COOKIES_FILE)])
        # The cookies now live in the browser; never leave a copy on disk.
        COOKIES_FILE.unlink(missing_ok=True)
        if loaded.returncode:
            emit(loaded)
            return loaded.returncode
    save_state({"initial_urls": [], "launched": True})
    print(f"launched a {'headed' if headed else 'headless'} Chrome{' with the user cookies' if cookies else ''}")
    return 0


def poll_page():
    expression = "(() => { const text = document.body?.innerText || ''; const lines = text.split(/\\n/).map(s => s.trim()).filter(Boolean); return {readyState: document.readyState, textLength: text.length, lastLine: lines.at(-1) || '', visibility: document.visibilityState}; })()"
    try:
        result = session_cli(["eval", expression], raw=True, timeout=5)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def settle() -> None:
    started = time.monotonic()
    timeout = 15
    previous_length = None
    # Settled means complete, unchanged text length across two polls, and no trailing Loading placeholder.
    while time.monotonic() < started + timeout:
        state = poll_page()
        if state:
            timeout = settle_timeout(state.get("visibility", "visible"))
            loading = state["lastLine"] in {"Loading…", "Loading..."}
            if state["readyState"] == "complete" and state["textLength"] == previous_length and not loading:
                return
            previous_length = state["textLength"]
        time.sleep(0.5)
    print(f"page did not settle within {timeout} seconds; continuing")


def command_open(url: str, force_new: bool = False) -> int:
    listed = run_cli(["list"])
    if listed.returncode:
        emit(listed)
        return listed.returncode
    if not session_exists(listed.stdout):
        attached = command_attach()
        if attached:
            return attached
    opened = session_cli(open_command(list_tabs(), load_initial_urls(), url, force_new))
    if opened.returncode:
        emit(opened)
        return opened.returncode
    settle()
    expression = "({url: location.href, title: document.title})"
    page = json_value(session_cli(["eval", expression], raw=True))
    print(f"final URL: {page['url']}")
    print(f"title: {page['title']}")
    note = find_site_note(page["url"])
    if note:
        print(f"site notes: {note}")
    return 0


def page_text(selector: str | None) -> str:
    selector_json = json.dumps(selector)
    expression = f"(() => {{ const selector = {selector_json}; const el = selector ? document.querySelector(selector) : document.querySelector('main') || document.body; return el?.innerText || ''; }})()"
    return str(json_value(session_cli(["eval", expression], raw=True)))


def collapse_blank_lines(text: str) -> str:
    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text)


def command_text(args: list[str]) -> int:
    maximum = 8000
    selector = None
    index = 0
    while index < len(args):
        if args[index] == "--max" and index + 1 >= len(args):
            print("usage: pwb text [css] [--max N]", file=sys.stderr)
            return 2
        if args[index] == "--max":
            try:
                maximum = max(0, int(args[index + 1]))
            except ValueError:
                print("pwb text: --max must be an integer", file=sys.stderr)
                return 2
            index += 2
        elif selector is None:
            selector = args[index]
            index += 1
        else:
            print("usage: pwb text [css] [--max N]", file=sys.stderr)
            return 2
    text = page_text(selector)
    if not text:
        settle()
        text = page_text(selector)
    text = collapse_blank_lines(text)
    total = len(text)
    if total > maximum:
        print(text[:maximum])
        print(f"[truncated: showing {maximum} of {total} characters]")
    else:
        print(text)
    return 0


def command_labels(pattern: str) -> int:
    pattern_json = json.dumps(pattern)
    expression = f"(() => {{ const re = new RegExp({pattern_json}, 'i'); const seen = new Set(); const out = []; for (const el of document.querySelectorAll('button, a, [role=button], [role=link], [role=option]')) {{ const raw = el.hasAttribute('aria-label') ? el.getAttribute('aria-label') : el.innerText; const name = (raw || '').replace(/\\s+/g, ' ').trim(); if (name && re.test(name) && !seen.has(name)) {{ seen.add(name); out.push(name); if (out.length === 200) break; }} re.lastIndex = 0; }} return out; }})()"
    labels = json_value(session_cli(["eval", expression], raw=True))
    for label in labels:
        print(label)
    return 0


def load_initial_urls() -> list[str]:
    initial_urls = load_state().get("initial_urls", [])
    return initial_urls if isinstance(initial_urls, list) else []


def page_visibility() -> str:
    return str(json_value(session_cli(["eval", "document.visibilityState"], raw=True)))


def command_front() -> int:
    result = session_cli(["run-code", "async page => { await page.bringToFront(); }"])
    emit(result)
    return result.returncode


def command_scroll(px: float, duration: float | None = None) -> int:
    if page_visibility() == "hidden":
        print(FRONT_HINT)
        return 1
    duration = default_scroll_duration(px) if duration is None else duration
    expression = f"(() => new Promise(resolve => {{ const distance = {json.dumps(px)}; const duration = {json.dumps(duration)}; const startY = scrollY; if (duration <= 0) {{ scrollTo(0, startY + distance); resolve(); return; }} const started = performance.now(); const step = now => {{ const progress = Math.min((now - started) / duration, 1); scrollTo(0, startY + distance * progress); if (progress < 1) requestAnimationFrame(step); else resolve(); }}; requestAnimationFrame(step); }}))()"
    result = session_cli(["eval", expression], timeout=max(5, duration / 1000 + 5))
    if result.returncode:
        emit(result)
    return result.returncode


def recording_name(name: str | None) -> str:
    return Path(name).name if name else time.strftime("recording-%Y%m%d-%H%M%S")


def command_record_start(name: str | None) -> int:
    if page_visibility() == "hidden":
        print(FRONT_HINT)
        return 1
    viewport = json_value(
        session_cli(["eval", "({width: innerWidth - innerWidth % 2, height: innerHeight - innerHeight % 2})"], raw=True)
    )
    name = recording_name(name)
    webm = CONFIG_DIR / f"{name}.webm"
    result = session_cli(
        ["video-start", str(webm), f"--size={viewport['width']}x{viewport['height']}", "--fps=25", "--cursor"]
    )
    if result.returncode:
        emit(result)
        return result.returncode
    state = load_state()
    state["recording"] = {"name": name, "width": viewport["width"]}
    save_state(state)
    emit(result)
    return 0


def run_conversion(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([resolve_command(args[0]), *args[1:]], text=True, capture_output=True, check=False)


def command_record_stop() -> int:
    result = session_cli(["video-stop"])
    if result.returncode:
        emit(result)
        return result.returncode
    cleanup = session_cli(["video-hide-actions"])
    if cleanup.returncode:
        emit(cleanup)
        return cleanup.returncode
    removed = session_cli(["eval", "document.querySelectorAll('x-pw-glass').forEach(element => element.remove())"])
    if removed.returncode:
        emit(removed)
        return removed.returncode
    try:
        webm = keep_largest_video(result.stdout)
    except FileNotFoundError as error:
        print(error)
        return 1
    recording = load_state().get("recording", {})
    name = recording.get("name", webm.stem) if isinstance(recording, dict) else webm.stem
    width = recording.get("width", 1000) if isinstance(recording, dict) else 1000
    output_dir = webm.parent
    mp4 = output_dir / f"{name}.mp4"
    gif = output_dir / f"{name}.gif"
    if shutil.which("ffmpeg") is None:
        print(webm.resolve())
        print(FFMPEG_HINT)
        return 0
    converted = run_conversion(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(webm),
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "slow",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            "scale=trunc(iw/2)*2:trunc(ih/2)*2",
            "-movflags",
            "+faststart",
            str(mp4),
        ]
    )
    if converted.returncode:
        emit(converted)
        return converted.returncode
    print(mp4.resolve())
    if shutil.which("gifski") is None:
        print(GIFSKI_HINT)
        return 0
    with tempfile.TemporaryDirectory(prefix="pwb-frames-", dir=CONFIG_DIR) as temporary:
        frames = Path(temporary)
        extracted = run_conversion(
            [
                "ffmpeg",
                "-i",
                str(webm),
                "-vf",
                f"fps=15,scale={min(1000, int(width))}:-1:flags=lanczos",
                str(frames / "frame-%06d.png"),
            ]
        )
        if extracted.returncode:
            emit(extracted)
            return extracted.returncode
        made_gif = run_conversion(
            ["gifski", "--fps", "15", "--quality", "70", "-o", str(gif), *map(str, sorted(frames.glob("*.png")))]
        )
        if made_gif.returncode:
            emit(made_gif)
            return made_gif.returncode
    print(gif.resolve())
    return 0


def command_done() -> int:
    listed = run_cli(["list"])
    if listed.returncode:
        emit(listed)
        return listed.returncode
    COOKIES_FILE.unlink(missing_ok=True)
    if not session_exists(listed.stdout):
        STATE_FILE.unlink(missing_ok=True)
        return 0
    if load_state().get("launched"):
        closed = session_cli(["close"])
        if closed.returncode:
            emit(closed)
            return closed.returncode
        STATE_FILE.unlink(missing_ok=True)
        return 0
    initial_urls = load_initial_urls()
    if not STATE_FILE.exists():
        initial_urls = [str(tab["url"]) for tab in list_tabs()]
    while True:
        tabs = list_tabs()
        close = tabs_to_close(tabs, initial_urls)
        if not close:
            break
        result = session_cli(["tab-close", str(close[0])])
        if result.returncode:
            emit(result)
            return result.returncode
        # Closing the session's last tab ends the session itself, so there is nothing left to detach.
        if len(tabs) == 1:
            STATE_FILE.unlink(missing_ok=True)
            return 0
    detached = session_cli(["detach"])
    if detached.returncode:
        emit(detached)
        return detached.returncode
    STATE_FILE.unlink(missing_ok=True)
    return 0


def passthrough(args: list[str]) -> int:
    result = session_cli(args)
    emit(result)
    return result.returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    ensure_config_dir()
    load_env()
    if shutil.which("playwright-cli") is None:
        print(INSTALL_HINT)
        return 2
    if not args:
        print("usage: pwb <command> [args...]", file=sys.stderr)
        return 2
    command, rest = args[0], args[1:]
    if command == "attach" and not rest:
        return command_attach()
    if command == "launch" and rest in ([], ["headed"]):
        return command_launch(headed=bool(rest))
    if command == "open" and len(rest) == 1:
        return command_open(rest[0])
    if command == "open" and len(rest) == 2 and rest[0] == "--new":
        return command_open(rest[1], force_new=True)
    if command == "wait" and not rest:
        settle()
        return 0
    if command == "text":
        return command_text(rest)
    if command == "labels" and len(rest) == 1:
        return command_labels(rest[0])
    if command == "front" and not rest:
        return command_front()
    if command == "scroll" and len(rest) in {1, 2}:
        try:
            px = float(rest[0])
            duration = float(rest[1]) if len(rest) == 2 else None
        except ValueError:
            print("usage: pwb scroll <px> [ms]", file=sys.stderr)
            return 2
        return command_scroll(px, duration)
    if command == "record" and rest[:1] == ["start"] and len(rest) in {1, 2}:
        return command_record_start(rest[1] if len(rest) == 2 else None)
    if command == "record" and rest == ["stop"]:
        return command_record_stop()
    if command == "done" and not rest:
        return command_done()
    return passthrough(args)


if __name__ == "__main__":
    raise SystemExit(main())
