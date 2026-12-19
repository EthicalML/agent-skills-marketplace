"""Tests for the chrome-browser setup helper."""

from __future__ import annotations

import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SETUP_PATH = Path(__file__).resolve().parent.parent / "plugins/browser/skills/chrome-browser/setup.py"
SPEC = importlib.util.spec_from_file_location("chrome_browser_setup", SETUP_PATH)
assert SPEC and SPEC.loader
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class BrowserSetupTests(unittest.TestCase):
    def test_token_line_needs_a_value(self):
        self.assertTrue(setup.zshenv_has_token("export FOO=1\nexport PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n"))
        self.assertFalse(setup.zshenv_has_token("export PLAYWRIGHT_MCP_EXTENSION_TOKEN=\n"))
        self.assertFalse(setup.zshenv_has_token("# export PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n"))

    def test_placeholder_is_a_bare_export_line(self):
        self.assertTrue(setup.has_placeholder("export FOO=1\nexport PLAYWRIGHT_MCP_EXTENSION_TOKEN="))
        self.assertFalse(setup.has_placeholder("export PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc"))

    def test_undoubles_a_pasted_copy_button_line(self):
        pasted = "export PLAYWRIGHT_MCP_EXTENSION_TOKEN=PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n"
        self.assertEqual(setup.undouble_name(pasted), "export PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n")
        self.assertEqual(
            setup.undouble_name("export PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n"),
            "export PLAYWRIGHT_MCP_EXTENSION_TOKEN=abc\n",
        )

    def test_extension_found_in_any_chrome_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            profiles = Path(temporary)
            self.assertFalse(setup.extension_installed(profiles))
            (profiles / "Profile 2/Extensions" / setup.EXTENSION_ID).mkdir(parents=True)
            self.assertTrue(setup.extension_installed(profiles))

    def test_token_page_is_the_extensions_manage_page(self):
        # Playwright MCP Bridge 0.6.0 ships connect.html and manage.html; status.html no longer exists.
        self.assertEqual(setup.MANAGE_URL, f"chrome-extension://{setup.EXTENSION_ID}/manage.html")

    def test_token_appends_placeholder_once_and_opens_page_and_editor(self):
        with tempfile.TemporaryDirectory() as temporary:
            zshenv = Path(temporary) / ".zshenv"
            zshenv.write_text("export FOO=1", encoding="utf-8")
            done = mock.Mock(returncode=0)
            with (
                mock.patch.object(setup, "WINDOWS", False),
                mock.patch.object(setup, "ZSHENV", zshenv),
                mock.patch.object(setup.subprocess, "run", return_value=done) as run,
            ):
                self.assertEqual(setup.command_token(), 0)
                self.assertEqual(setup.command_token(), 0)
            self.assertEqual(zshenv.read_text(encoding="utf-8"), "export FOO=1\nexport PLAYWRIGHT_MCP_EXTENSION_TOKEN=")
            self.assertEqual(run.call_args_list[0].args[0], ["open", "-a", "Google Chrome", setup.MANAGE_URL])
            self.assertEqual(run.call_args_list[1].args[0], ["open", "-t", str(zshenv.resolve())])

    def test_token_keeps_a_symlinked_zshenv_a_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "dotfiles.zshenv"
            target.write_text("export FOO=1\n", encoding="utf-8")
            link = Path(temporary) / ".zshenv"
            try:
                link.symlink_to(target)
            except OSError:
                self.skipTest("creating symlinks needs extra rights here (Windows without Developer Mode)")
            done = mock.Mock(returncode=0)
            with (
                mock.patch.object(setup, "WINDOWS", False),
                mock.patch.object(setup, "ZSHENV", link),
                mock.patch.object(setup.subprocess, "run", return_value=done) as run,
            ):
                self.assertEqual(setup.command_token(), 0)
            self.assertTrue(link.is_symlink())
            self.assertTrue(target.read_text(encoding="utf-8").endswith("\nexport PLAYWRIGHT_MCP_EXTENSION_TOKEN="))
            self.assertEqual(run.call_args_list[1].args[0], ["open", "-t", str(target.resolve())])

    def test_check_reports_missing_parts_and_placeholder(self):
        with tempfile.TemporaryDirectory() as temporary:
            zshenv = Path(temporary) / ".zshenv"
            zshenv.write_text("export PLAYWRIGHT_MCP_EXTENSION_TOKEN=\n", encoding="utf-8")
            with (
                mock.patch.object(setup, "WINDOWS", False),
                mock.patch.object(setup, "ZSHENV", zshenv),
                mock.patch.object(setup, "CHROME_PROFILES", Path(temporary)),
                mock.patch.dict(setup.os.environ, {setup.TOKEN_NAME: ""}),
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(setup.command_check(), 1)
            self.assertIn("Playwright extension: MISSING", output.getvalue())
            self.assertIn("extension token: MISSING", output.getvalue())
            self.assertIn("paste the token after the =", output.getvalue())

    def test_check_names_playwright_cli_in_npm_global_bin_off_path(self):
        # pixi's Node keeps npm-global binaries in <npm prefix -g>/bin, which is not on PATH.
        with tempfile.TemporaryDirectory() as temporary:
            prefix = Path(temporary) / "prefix"
            (prefix / "bin").mkdir(parents=True)
            (prefix / "bin/playwright-cli").touch()
            npm = mock.Mock(returncode=0, stdout=f"{prefix}\n")
            with (
                mock.patch.object(setup, "ZSHENV", Path(temporary) / ".zshenv"),
                mock.patch.object(setup.shutil, "which", return_value=None),
                mock.patch.object(setup.subprocess, "run", return_value=npm) as run,
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(setup.command_check(), 1)
            self.assertEqual(run.call_args.args[0], ["npm", "prefix", "-g"])
            self.assertIn("playwright-cli: MISSING", output.getvalue())
            self.assertIn(f"{prefix}/bin/playwright-cli", output.getvalue())
            self.assertIn(f"ln -sf {prefix}/bin/playwright-cli ~/.local/bin/playwright-cli", output.getvalue())

    def test_check_survives_missing_npm(self):
        with tempfile.TemporaryDirectory() as temporary:
            with (
                mock.patch.object(setup, "ZSHENV", Path(temporary) / ".zshenv"),
                mock.patch.object(setup.shutil, "which", return_value=None),
                mock.patch.object(setup.subprocess, "run", side_effect=FileNotFoundError),
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(setup.command_check(), 1)
            self.assertIn("playwright-cli: MISSING", output.getvalue())

    def test_windows_chrome_candidates_cover_program_files_and_local_app_data(self):
        env = {"ProgramFiles": "C:/PF", "ProgramFiles(x86)": "C:/PF86", "LOCALAPPDATA": "C:/Local"}
        expected = [Path(root) / "Google/Chrome/Application/chrome.exe" for root in ("C:/PF", "C:/PF86", "C:/Local")]
        self.assertEqual(setup.windows_chrome_candidates(env), expected)
        self.assertEqual(setup.windows_chrome_candidates({"LOCALAPPDATA": "C:/Local"}), expected[2:])

    def test_finds_a_per_user_windows_chrome(self):
        with tempfile.TemporaryDirectory() as temporary:
            chrome = Path(temporary) / "Google/Chrome/Application/chrome.exe"
            env = {"ProgramFiles": os.path.join(temporary, "missing"), "LOCALAPPDATA": temporary}
            self.assertIsNone(setup.find_windows_chrome(env))
            chrome.parent.mkdir(parents=True)
            chrome.write_bytes(b"")
            self.assertEqual(setup.find_windows_chrome(env), chrome)

    def test_windows_check_accepts_a_registry_token_and_ignores_zshenv(self):
        with tempfile.TemporaryDirectory() as temporary:
            zshenv = Path(temporary) / ".zshenv"
            with (
                mock.patch.object(setup, "WINDOWS", True),
                mock.patch.object(setup, "ZSHENV", zshenv),
                mock.patch.object(setup, "CHROME_PROFILES", Path(temporary)),
                mock.patch.object(setup, "chrome_installed", return_value=True),
                mock.patch.object(setup, "registry_has_token", return_value=True),
                mock.patch.dict(setup.os.environ, {setup.TOKEN_NAME: ""}),
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(setup.command_check(), 1)
            self.assertIn("extension token: ok", output.getvalue())
            self.assertIn("Playwright extension: MISSING", output.getvalue())
            self.assertNotIn("zshenv", output.getvalue())
            self.assertFalse(zshenv.exists())

    def test_windows_token_opens_status_page_in_chrome_and_explains_setx(self):
        with tempfile.TemporaryDirectory() as temporary:
            zshenv = Path(temporary) / ".zshenv"
            chrome = Path(temporary) / "chrome.exe"
            with (
                mock.patch.object(setup, "WINDOWS", True),
                mock.patch.object(setup, "ZSHENV", zshenv),
                mock.patch.object(setup, "find_windows_chrome", return_value=chrome),
                mock.patch.object(setup.subprocess, "Popen") as popen,
                mock.patch.object(setup.subprocess, "run") as run,
                mock.patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(setup.command_token(), 0)
            popen.assert_called_once_with([str(chrome), setup.MANAGE_URL])
            run.assert_not_called()
            self.assertIn(f"setx {setup.TOKEN_NAME} <token>", output.getvalue())
            self.assertFalse(zshenv.exists())

    def test_windows_extension_without_chrome_fails(self):
        with (
            mock.patch.object(setup, "WINDOWS", True),
            mock.patch.object(setup, "find_windows_chrome", return_value=None),
            mock.patch.object(setup.subprocess, "Popen") as popen,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(setup.command_extension(), 1)
        popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
