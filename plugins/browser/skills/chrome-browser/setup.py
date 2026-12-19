#!/usr/bin/env python3
"""Check and guide the chrome-browser setup on macOS and Windows: playwright-cli, Chrome, the Playwright extension and its token."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
STORE_URL = f"https://chromewebstore.google.com/detail/{EXTENSION_ID}"
MANAGE_URL = f"chrome-extension://{EXTENSION_ID}/manage.html"
WINDOWS = sys.platform == "win32"
CHROME_APP = Path("/Applications/Google Chrome.app")
CHROME_EXE = Path("Google/Chrome/Application/chrome.exe")
if WINDOWS:
    CHROME_PROFILES = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Google/Chrome/User Data"
else:
    CHROME_PROFILES = Path.home() / "Library/Application Support/Google/Chrome"
ZSHENV = Path.home() / ".zshenv"
TOKEN_NAME = "PLAYWRIGHT_MCP_EXTENSION_TOKEN"
PLACEHOLDER = f"export {TOKEN_NAME}="


def extension_installed(profiles: Path | None = None) -> bool:
    return any((profiles or CHROME_PROFILES).glob(f"*/Extensions/{EXTENSION_ID}"))


def windows_chrome_candidates(env: Mapping[str, str] | None = None) -> list[Path]:
    # Keep os.environ itself: its lookups are case-insensitive on Windows, a dict copy's are not.
    env = os.environ if env is None else env
    return [
        Path(env[name]) / CHROME_EXE for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if env.get(name)
    ]


def find_windows_chrome(env: Mapping[str, str] | None = None) -> Path | None:
    return next((path for path in windows_chrome_candidates(env) if path.is_file()), None)


def chrome_installed() -> bool:
    return find_windows_chrome() is not None if WINDOWS else CHROME_APP.is_dir()


def registry_has_token() -> bool:
    """True when HKCU\\Environment holds a non-empty token; the value itself is never shown."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            value, _ = winreg.QueryValueEx(key, TOKEN_NAME)
    except OSError:
        return False
    return bool(str(value).strip())


def open_in_chrome(url: str) -> int:
    if not WINDOWS:
        return subprocess.run(["open", "-a", "Google Chrome", url], check=False).returncode
    chrome = find_windows_chrome()
    if chrome is None:
        print("Google Chrome: MISSING")
        return 1
    # Popen, not run: a freshly started chrome.exe stays alive as the browser itself.
    subprocess.Popen([str(chrome), url])
    return 0


def zshenv_has_token(text: str) -> bool:
    return bool(re.search(rf"^\s*export\s+{TOKEN_NAME}=\S+", text, re.MULTILINE))


def has_placeholder(text: str) -> bool:
    return any(line.strip() == PLACEHOLDER for line in text.splitlines())


def undouble_name(text: str) -> str:
    # The extension's copy button copies NAME=value, so pasting it after the placeholder doubles the name.
    return text.replace(f"{PLACEHOLDER}{TOKEN_NAME}=", PLACEHOLDER)


def read_zshenv() -> str:
    return ZSHENV.read_text(encoding="utf-8") if ZSHENV.is_file() else ""


def npm_global_cli() -> Path | None:
    # Some Node installs (pixi's, for one) put npm-global binaries in <npm prefix -g>/bin, which is not on PATH.
    try:
        prefix = subprocess.run(
            ["npm", "prefix", "-g"], capture_output=True, text=True, timeout=20, check=False
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    cli = Path(prefix) / "bin/playwright-cli"
    return cli if prefix and cli.is_file() else None


def command_check() -> int:
    if WINDOWS:
        return report_checks(
            {
                "playwright-cli": shutil.which("playwright-cli") is not None,
                "Google Chrome": chrome_installed(),
                "Playwright extension": extension_installed(),
                "extension token": bool(os.environ.get(TOKEN_NAME)) or registry_has_token(),
            }
        )
    zshenv = read_zshenv()
    if undouble_name(zshenv) != zshenv:
        zshenv = undouble_name(zshenv)
        ZSHENV.write_text(zshenv, encoding="utf-8")
        print("fixed the doubled variable name in ~/.zshenv")
    checks = {
        "playwright-cli": shutil.which("playwright-cli") is not None,
        "Google Chrome": chrome_installed(),
        "Playwright extension": extension_installed(),
        "extension token": bool(os.environ.get(TOKEN_NAME)) or zshenv_has_token(zshenv),
    }
    result = report_checks(checks)
    if has_placeholder(zshenv):
        print(f"~/.zshenv has an empty {PLACEHOLDER} line: paste the token after the =")
    return result


def report_checks(checks: dict[str, bool]) -> int:
    for name, ok in checks.items():
        print(f"{name}: {'ok' if ok else 'MISSING'}")
        if name == "playwright-cli" and not ok and (cli := npm_global_cli()):
            print(
                f"  installed at {cli} but not on PATH: run `mkdir -p ~/.local/bin && ln -sf {cli} ~/.local/bin/playwright-cli` (with ~/.local/bin on PATH), or add {cli.parent} to PATH"
            )
    return 0 if all(checks.values()) else 1


def command_extension() -> int:
    return open_in_chrome(STORE_URL)


def command_token() -> int:
    opened = open_in_chrome(MANAGE_URL)
    if opened:
        return opened
    if WINDOWS:
        print(f"On the manage page, copy the token, then save it as a User environment variable named {TOKEN_NAME}.")
        print(f"In a new PowerShell window, run: setx {TOKEN_NAME} <token>  (paste only the value after the =)")
        print("Then close and reopen your terminals and agent sessions so they pick it up.")
        return 0
    zshenv = read_zshenv()
    if not has_placeholder(zshenv):
        prefix = "" if not zshenv or zshenv.endswith("\n") else "\n"
        with ZSHENV.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{PLACEHOLDER}")
    # Open the real file: an editor saving through a dotfiles symlink can replace the link with a copy.
    return subprocess.run(["open", "-t", str(ZSHENV.resolve())], check=False).returncode


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    commands = {"check": command_check, "extension": command_extension, "token": command_token}
    if len(args) != 1 or args[0] not in commands:
        print("usage: setup.py check|extension|token", file=sys.stderr)
        return 2
    return commands[args[0]]()


if __name__ == "__main__":
    raise SystemExit(main())
