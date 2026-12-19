"""Tests for the chrome-browser playwright-cli wrapper. None of them needs Node or playwright-cli."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PWB_PATH = Path(__file__).resolve().parent.parent / "plugins/browser/skills/chrome-browser/pwb.py"
SPEC = importlib.util.spec_from_file_location("chrome_browser_pwb", PWB_PATH)
assert SPEC and SPEC.loader
pwb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pwb)


# npm's cmd-shim output for a global playwright-cli install (current and npm 6 formats).
NPM_SHIM = (
    "@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\nCALL :find_dp0\r\n\r\n"
    'IF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n  SET "_prog=node"\r\n'
    "  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n"
    'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  '
    '"%dp0%\\node_modules\\@playwright\\cli\\playwright-cli.js" %*\r\n'
)
OLD_NPM_SHIM = (
    '@IF EXIST "%~dp0\\node.exe" (\r\n  "%~dp0\\node.exe"  "%~dp0\\node_modules\\@playwright\\cli\\playwright-cli.js" %*\r\n'
    ") ELSE (\r\n  @SETLOCAL\r\n  @SET PATHEXT=%PATHEXT:;.JS;=;%\r\n"
    '  node  "%~dp0\\node_modules\\@playwright\\cli\\playwright-cli.js" %*\r\n)\r\n'
)
URL_WITH_AMPERSAND = "https://example.com/search?q=a&page=2"
REGEX_WITH_PIPE = "\\d(am|pm)^to"


def cmd_exe_split(command_line: str) -> list[str]:
    # cmd.exe ends a command at an unquoted & | < >; ^ escapes the next character outside quotes.
    segments, current, quoted, index = [], "", False, 0
    while index < len(command_line):
        char = command_line[index]
        if char == '"':
            quoted = not quoted
        elif char == "^" and not quoted:
            index += 1
            char = command_line[index : index + 1]
        elif char in "&|<>" and not quoted:
            segments.append(current)
            current, index = "", index + 1
            continue
        current += char
        index += 1
    return [*segments, current]


def segments_seen_by_windows(argv: list[str]) -> list[str]:
    # CreateProcess gets list2cmdline(argv); only a .cmd/.bat target hands that line to cmd.exe.
    command_line = subprocess.list2cmdline(argv)
    return cmd_exe_split(command_line) if argv[0].lower().endswith((".cmd", ".bat")) else [command_line]


def run_cli_as_windows(shim: str, args: list[str], node: str | None = None) -> list[str]:
    done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
    with (
        mock.patch.object(pwb.sys, "platform", "win32"),
        mock.patch.object(pwb.shutil, "which", side_effect=lambda name: shim if name == "playwright-cli" else node),
        mock.patch.object(pwb.subprocess, "run", return_value=done) as run,
    ):
        pwb.run_cli(args)
    return run.call_args.args[0]


class BrowserPwbTests(unittest.TestCase):
    def test_redacts_tokens(self):
        text = "open chrome-extension://abcdefghijkl/connect.html?token=top-secret&foo=bar) token=second value"
        self.assertEqual(
            pwb.redact_tokens(text),
            "open chrome-extension://abcdefghijkl/connect.html?token=REDACTED&foo=bar) token=REDACTED value",
        )

    def test_rewrites_relative_artifact_paths(self):
        output = "[Snapshot](.playwright-cli/page-123.yml)\n.playwright-cli/screenshot.png\n"
        self.assertEqual(
            pwb.rewrite_artifact_paths(output, Path("/config/browser")),
            "[Snapshot](/config/browser/.playwright-cli/page-123.yml)\n/config/browser/.playwright-cli/screenshot.png\n",
        )

    def test_rewrites_windows_style_artifact_paths(self):
        self.assertEqual(
            pwb.rewrite_artifact_paths("[Snapshot](.playwright-cli\\page-1.yml)\n", Path("/config/browser")),
            "[Snapshot](/config/browser/.playwright-cli/page-1.yml)\n",
        )

    def test_run_cli_uses_the_resolved_playwright_cli_path(self):
        # npm installs playwright-cli.cmd on Windows; a bare name fails with WinError 2 without a shell.
        resolved = "C:/Users/me/AppData/Roaming/npm/playwright-cli.cmd"
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with (
            mock.patch.object(pwb.shutil, "which", return_value=resolved),
            mock.patch.object(pwb.subprocess, "run", return_value=done) as run,
        ):
            pwb.run_cli(["list"])
        self.assertEqual(run.call_args.args[0], [resolved, "list"])

    def test_cmd_exe_simulator_splits_an_npm_shim_command_line(self):
        # Without the fix this is what Windows does: the .cmd runs through cmd.exe, which cuts the URL at &.
        for arg in (URL_WITH_AMPERSAND, REGEX_WITH_PIPE):
            argv = [r"C:\npm\playwright-cli.cmd", "-s=pwb", "goto", arg]
            self.assertEqual(len(segments_seen_by_windows(argv)), 2)

    def test_run_cli_bypasses_cmd_exe_for_the_npm_shim(self):
        for shim_text in (NPM_SHIM, OLD_NPM_SHIM):
            for args in (["-s=pwb", "goto", URL_WITH_AMPERSAND], ["-s=pwb", "labels", REGEX_WITH_PIPE]):
                with self.subTest(shim=shim_text[:20], args=args), tempfile.TemporaryDirectory() as temporary:
                    shim = Path(temporary) / "playwright-cli.cmd"
                    shim.write_text(shim_text, encoding="utf-8")
                    (Path(temporary) / "node.exe").write_text("", encoding="utf-8")
                    argv = run_cli_as_windows(str(shim), args)
                    self.assertEqual(argv[0], str(Path(temporary) / "node.exe"))
                    self.assertTrue(argv[1].endswith("playwright-cli.js"))
                    self.assertEqual(argv[2:], args)
                    self.assertEqual(segments_seen_by_windows(argv), [subprocess.list2cmdline(argv)])

    def test_run_cli_finds_node_on_path_when_the_shim_has_none_beside_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            shim = Path(temporary) / "playwright-cli.cmd"
            shim.write_text(NPM_SHIM, encoding="utf-8")
            argv = run_cli_as_windows(str(shim), ["list"], node=r"C:\nodejs\node.exe")
        self.assertEqual(argv[0], r"C:\nodejs\node.exe")

    def test_run_cli_refuses_cmd_exe_metacharacters_through_an_unknown_shim(self):
        with tempfile.TemporaryDirectory() as temporary:
            shim = Path(temporary) / "playwright-cli.cmd"
            shim.write_text("@echo off\r\nsomething-else %*\r\n", encoding="utf-8")
            self.assertEqual(run_cli_as_windows(str(shim), ["list"]), [str(shim), "list"])
            with (
                mock.patch.object(pwb.sys, "platform", "win32"),
                mock.patch.object(pwb.shutil, "which", return_value=str(shim)),
                mock.patch.object(pwb.subprocess, "run") as run,
            ):
                result = pwb.run_cli(["-s=pwb", "goto", URL_WITH_AMPERSAND])
        run.assert_not_called()
        self.assertEqual(result.returncode, 2)

    def test_conversion_tools_are_resolved_too(self):
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with (
            mock.patch.object(pwb.shutil, "which", return_value="C:/tools/ffmpeg.exe"),
            mock.patch.object(pwb.subprocess, "run", return_value=done) as run,
        ):
            pwb.run_conversion(["ffmpeg", "-i", "in.webm"])
        self.assertEqual(run.call_args.args[0], ["C:/tools/ffmpeg.exe", "-i", "in.webm"])

    def test_site_note_lookup_strips_www_and_falls_back_through_subdomains(self):
        with tempfile.TemporaryDirectory() as temporary:
            notes = Path(temporary)
            github = notes / "github.com.md"
            github.write_text("notes", encoding="utf-8")
            self.assertEqual(pwb.find_site_note("https://www.github.com/inbox", notes), github.resolve())
            self.assertEqual(pwb.find_site_note("https://a.b.github.com/path", notes), github.resolve())
            self.assertIsNone(pwb.find_site_note("https://example.org", notes))

    def test_parses_tab_list(self):
        output = "- 0: [Connect](chrome-extension://abc/connect.html?token=secret)\n- 1: (current) [Example](https://example.com/a_(b))\n"
        self.assertEqual(
            pwb.parse_tab_list(output),
            [
                {
                    "index": 0,
                    "current": False,
                    "title": "Connect",
                    "url": "chrome-extension://abc/connect.html?token=secret",
                },
                {"index": 1, "current": True, "title": "Example", "url": "https://example.com/a_(b)"},
            ],
        )

    def test_done_selection_closes_connect_and_created_tabs_but_keeps_shared_initial_tab(self):
        connect = "chrome-extension://abc/connect.html?token=secret"
        shared = "https://mail.example.com/inbox"
        tabs = [
            {"index": 0, "url": connect},
            {"index": 1, "url": shared},
            {"index": 2, "url": "https://news.ycombinator.com/"},
            {"index": 3, "url": "https://linear.app/workspace/inbox"},
        ]
        self.assertEqual(pwb.tabs_to_close(tabs, [connect, shared]), [3, 2, 0])

    def test_open_reuses_connect_page(self):
        tabs = [{"current": True, "url": "chrome-extension://abc/connect.html?token=secret"}]
        self.assertEqual(
            pwb.open_command(tabs, [tabs[0]["url"]], "https://example.com"), ["goto", "https://example.com"]
        )

    def test_open_reuses_agent_tab(self):
        tabs = [{"current": True, "url": "https://agent.example.com"}]
        self.assertEqual(
            pwb.open_command(tabs, ["https://shared.example.com"], "https://example.com"),
            ["goto", "https://example.com"],
        )

    def test_open_does_not_reuse_user_shared_tab(self):
        shared = "https://shared.example.com"
        tabs = [{"current": True, "url": shared}]
        self.assertEqual(pwb.open_command(tabs, [shared], "https://example.com"), ["tab-new", "https://example.com"])

    def test_open_new_forces_new_tab(self):
        tabs = [{"current": True, "url": "chrome-extension://abc/connect.html?token=secret"}]
        self.assertEqual(
            pwb.open_command(tabs, [tabs[0]["url"]], "https://example.com", True), ["tab-new", "https://example.com"]
        )

    def test_open_attaches_when_session_is_missing(self):
        completed = subprocess.CompletedProcess([], 0, stdout="(no browsers)\n", stderr="")
        opened = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        page = subprocess.CompletedProcess([], 0, stdout='{"url":"https://example.com","title":"Example"}', stderr="")
        tabs = [{"current": True, "url": "chrome-extension://abc/connect.html?token=secret"}]
        with (
            mock.patch.object(pwb, "run_cli", return_value=completed),
            mock.patch.object(pwb, "command_attach", return_value=0) as attach,
            mock.patch.object(pwb, "list_tabs", return_value=tabs),
            mock.patch.object(pwb, "load_initial_urls", return_value=[tabs[0]["url"]]),
            mock.patch.object(pwb, "session_cli", side_effect=[opened, page]) as session,
            mock.patch.object(pwb, "settle"),
            mock.patch.object(pwb, "find_site_note", return_value=None),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(pwb.command_open("https://example.com"), 0)
        attach.assert_called_once_with()
        self.assertEqual(session.call_args_list[0].args[0], ["goto", "https://example.com"])

    def test_launch_loads_cookies_then_deletes_the_copy(self):
        ok = subprocess.CompletedProcess([], 0, stdout="(no browsers)\n", stderr="")
        with tempfile.TemporaryDirectory() as temporary:
            cookies = Path(temporary) / "cookies.json"
            state = Path(temporary) / "state.json"

            def export():
                cookies.write_text("{}", encoding="utf-8")
                return True

            with (
                mock.patch.object(pwb, "COOKIES_FILE", cookies),
                mock.patch.object(pwb, "STATE_FILE", state),
                mock.patch.object(pwb, "run_cli", return_value=ok),
                mock.patch.object(pwb, "export_cookies", side_effect=export),
                mock.patch.object(pwb, "session_cli", return_value=ok) as session,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                self.assertEqual(pwb.command_launch(headed=True), 0)
            self.assertEqual(session.call_args_list[0].args[0], ["open", "--browser=chrome", "--headed"])
            self.assertEqual(session.call_args_list[1].args[0], ["state-load", str(cookies)])
            self.assertFalse(cookies.exists())
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), {"initial_urls": [], "launched": True})

    def test_launch_refuses_when_a_session_is_running(self):
        listed = subprocess.CompletedProcess([], 0, stdout=f"- {pwb.SESSION}:\n", stderr="")
        with (
            mock.patch.object(pwb, "run_cli", return_value=listed),
            mock.patch.object(pwb, "export_cookies") as export,
            mock.patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(pwb.command_launch(headed=False), 1)
        export.assert_not_called()
        self.assertIn("run pwb done first", output.getvalue())

    def test_done_closes_a_launched_browser(self):
        listed = subprocess.CompletedProcess([], 0, stdout=f"- {pwb.SESSION}:\n", stderr="")
        closed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.json"
            state.write_text('{"initial_urls": [], "launched": true}', encoding="utf-8")
            with (
                mock.patch.object(pwb, "STATE_FILE", state),
                mock.patch.object(pwb, "COOKIES_FILE", Path(temporary) / "cookies.json"),
                mock.patch.object(pwb, "run_cli", return_value=listed),
                mock.patch.object(pwb, "session_cli", return_value=closed) as session,
            ):
                self.assertEqual(pwb.command_done(), 0)
            session.assert_called_once_with(["close"])
            self.assertFalse(state.exists())

    def test_largest_video_wins_and_stubs_are_deleted(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            stub = directory / "demo.webm"
            real = directory / "demo-1.webm"
            stub.write_bytes(b"stub")
            real.write_bytes(b"real video")
            output = "- [Video](./demo.webm)\n- [Video](./demo-1.webm)\n"
            self.assertEqual(pwb.keep_largest_video(output, directory), real.resolve())
            self.assertFalse(stub.exists())
            self.assertEqual(real.read_bytes(), b"real video")

    def test_settle_timeout_depends_on_visibility(self):
        self.assertEqual(pwb.settle_timeout("visible"), 15)
        self.assertEqual(pwb.settle_timeout("hidden"), 40)

    def test_default_scroll_duration_is_500_pixels_per_second(self):
        self.assertEqual(pwb.default_scroll_duration(250), 500.0)
        self.assertEqual(pwb.default_scroll_duration(-250), 500.0)

    def test_record_stop_without_ffmpeg_prints_exact_hint(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            video = directory / "demo.webm"
            video.write_bytes(b"video")
            stopped = subprocess.CompletedProcess([], 0, stdout="- [Video](./demo.webm)\n", stderr="")
            cleaned = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            removed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with (
                mock.patch.object(pwb, "CONFIG_DIR", directory),
                mock.patch.object(pwb, "session_cli", side_effect=[stopped, cleaned, removed]),
                mock.patch.object(pwb, "load_state", return_value={"recording": {"name": "demo", "width": 800}}),
                mock.patch.object(pwb.shutil, "which", return_value=None),
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(pwb.command_record_stop(), 0)
            self.assertEqual(output.getvalue(), f"{video.resolve()}\n{pwb.FFMPEG_HINT}\n")

    def test_record_stop_without_gifski_prints_mp4_and_exact_hint(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            video = directory / "demo.webm"
            video.write_bytes(b"video")
            stopped = subprocess.CompletedProcess([], 0, stdout="- [Video](./demo.webm)\n", stderr="")
            cleaned = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            removed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            converted = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with (
                mock.patch.object(pwb, "CONFIG_DIR", directory),
                mock.patch.object(pwb, "session_cli", side_effect=[stopped, cleaned, removed]),
                mock.patch.object(pwb, "load_state", return_value={"recording": {"name": "demo", "width": 800}}),
                mock.patch.object(pwb.shutil, "which", side_effect=["/usr/bin/ffmpeg", None]),
                mock.patch.object(pwb, "run_conversion", return_value=converted),
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(pwb.command_record_stop(), 0)
            self.assertEqual(output.getvalue(), f"{(directory / 'demo.mp4').resolve()}\n{pwb.GIFSKI_HINT}\n")

    def test_missing_playwright_cli_exits_two_with_exact_hint(self):
        env = os.environ.copy()
        env["PATH"] = str(Path(sys.executable).parent)
        with tempfile.TemporaryDirectory() as home:
            env["HOME"] = home
            result = subprocess.run(
                [sys.executable, str(PWB_PATH), "attach"], text=True, capture_output=True, env=env, check=False
            )
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, pwb.INSTALL_HINT + "\n")
        self.assertEqual(result.stderr, "")

    def test_two_agents_get_separate_sessions(self):
        stub = '#!/bin/sh\ncase "$1" in\n list) echo "### Browsers"; [ -f "$HOME/sessions" ] && sed \'s/$/:/;s/^/- /\' "$HOME/sessions"; exit 0;;\n attach) for a in "$@"; do case $a in --session=*) echo "${a#--session=}" >> "$HOME/sessions";; esac; done; echo attached; exit 0;;\n *) echo \'[]\'; exit 0;;\nesac\n'
        with tempfile.TemporaryDirectory() as temporary:
            bin_dir = Path(temporary) / "bin"
            bin_dir.mkdir()
            (bin_dir / "playwright-cli").write_text(stub, encoding="utf-8")
            (bin_dir / "playwright-cli").chmod(0o755)
            env = {
                **os.environ,
                "HOME": temporary,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "PLAYWRIGHT_MCP_EXTENSION_TOKEN": "x",
            }
            outputs = []
            for agent in ("agent-a", "agent-b"):
                result = subprocess.run(
                    [sys.executable, str(PWB_PATH), "attach"],
                    text=True,
                    capture_output=True,
                    env={**env, "PWB_SESSION": agent},
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                outputs.append(result.stdout)
            self.assertNotIn("reusing", outputs[1])
            self.assertEqual((Path(temporary) / "sessions").read_text(encoding="utf-8").split(), ["agent-a", "agent-b"])
            again = subprocess.run(
                [sys.executable, str(PWB_PATH), "attach"],
                text=True,
                capture_output=True,
                env={**env, "PWB_SESSION": "agent-a"},
                check=False,
            )
            self.assertIn("reusing playwright-cli session agent-a", again.stdout)

    def test_default_session_is_named_after_the_agent_process(self):
        chain = {
            100: subprocess.CompletedProcess([], 0, stdout=" 90 /bin/zsh\n", stderr=""),
            90: subprocess.CompletedProcess([], 0, stdout=" 80 claude\n", stderr=""),
        }
        with (
            mock.patch.dict(os.environ, {"PWB_SESSION": ""}),
            mock.patch.object(pwb.os, "getppid", return_value=100),
            mock.patch.object(pwb.subprocess, "run", side_effect=lambda args, **_: chain[int(args[-1])]),
        ):
            self.assertEqual(pwb.agent_session(), "pwb-90")
        with (
            mock.patch.dict(os.environ, {"PWB_SESSION": ""}),
            mock.patch.object(pwb.subprocess, "run", side_effect=OSError),
        ):
            self.assertEqual(pwb.agent_session(), "pwb")

    def test_session_override_cannot_escape_the_config_dir(self):
        with mock.patch.dict(os.environ, {"PWB_SESSION": "../x"}):
            name = pwb.agent_session()
        self.assertRegex(name, r"^[A-Za-z0-9_-]+$")
        self.assertEqual((pwb.CONFIG_DIR / f"{name}.state.json").resolve().parent, pwb.CONFIG_DIR.resolve())

    def test_slow_ps_falls_back_to_the_shared_name(self):
        with (
            mock.patch.dict(os.environ, {"PWB_SESSION": ""}),
            mock.patch.object(pwb.subprocess, "run", side_effect=subprocess.TimeoutExpired("ps", 2)),
        ):
            self.assertEqual(pwb.agent_session(), "pwb")


if __name__ == "__main__":
    unittest.main()
