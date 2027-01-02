"""disk-cleanup's act.py on a made-up home folder. Nothing outside of it is touched."""

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SKILL = pathlib.Path(__file__).resolve().parents[1] / "plugins/dev-utilities/skills/disk-cleanup"


class DiskCleanup(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = pathlib.Path(self.temp.name).resolve() / "home"
        self.env = {**os.environ, "HOME": str(self.home), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
        self.file("app/.gitignore", "target/\nscratch/\n.env\nbuild/\n")
        self.git("app", "init", "-q", "-b", "main")
        self.git("app", "add", ".gitignore")
        self.git("app", "commit", "-qm", "first")

    def file(self, name, text="x"):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def git(self, folder, *args):
        subprocess.run(["git", "-C", str(self.home / folder), *args], env=self.env, check=True, capture_output=True)

    def act(self, *args):
        done = subprocess.run([sys.executable, str(SKILL / "scripts/act.py"), *map(str, args)], env=self.env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def plan(self, items, keep=()):
        """items: id -> (tier, path under the home folder)."""
        tiers = {}
        for name, (tier, path) in items.items():
            tiers.setdefault(tier, []).append({"id": name, "gb": 1, "name": name, "paths": [str(self.home / path)]})
        plan = self.file("work/plan.json", json.dumps({"title": "t", "breakdown": [], "keep": [str(self.home / k) for k in keep],
                                                        "tiers": [{"id": t, "name": t, "items": i} for t, i in tiers.items()]}))
        self.act("look", plan)
        return plan

    def run_ticked(self, plan, *ids, extra=()):
        choices = self.file("work/choices.md", "".join(f"- [x] {i} (1 GB) [id:{i}]\n" for i in ids))
        return self.act("run", plan, choices, *extra)

    def warned(self, plan):
        return {i["id"]: i.get("warn", "") for t in json.loads(plan.read_text())["tiers"] for i in t["items"]}

    def trashed(self):
        return sorted(p.name for p in self.home.glob(".Trash/cleanup-*/*"))

    def test_build_output_and_cache_go_and_unticked_stays(self):
        self.file("app/target/a.o")
        self.file(".npm/_cacache/x")
        self.file("app/scratch/notes.txt")
        plan = self.plan({"t": ("easy", "app/target"), "c": ("quick", ".npm/_cacache"), "n": ("easy", "app/scratch")})
        self.run_ticked(plan, "t", "c")
        self.assertFalse((self.home / "app/target").exists())
        self.assertFalse((self.home / ".npm/_cacache").exists())
        self.assertTrue((self.home / "app/scratch/notes.txt").exists())
        self.assertEqual(self.trashed(), [])

    def test_what_cannot_be_made_again_only_goes_to_the_trash(self):
        self.file("app/scratch/notes.txt")
        self.file("app/target/.env")
        self.file("house/build/photo.jpg")
        self.git(".", "init", "-q", "copy")
        self.file("copy/work.txt")
        self.git("copy", "add", "work.txt")
        self.git("copy", "commit", "-qm", "only here")
        plan = self.plan({"s": ("easy", "app/scratch"), "e": ("easy", "app/target"), "p": ("easy", "house/build"), "c": ("quick", "copy")})
        warn = self.warned(plan)
        self.assertIn("in no git", warn["s"])
        self.assertIn(".env", warn["e"])
        self.assertIn("in no git", warn["p"])
        self.assertIn("only in this copy", warn["c"])
        self.run_ticked(plan, "s", "e", "p", "c")
        self.assertEqual(self.trashed(), ["c-0-copy", "e-0-target", "p-0-build", "s-0-scratch"])

    def test_a_clean_worktree_is_removed_and_a_changed_one_is_warned(self):
        self.git("app", "worktree", "add", "-q", "../done", "-b", "done")
        self.git("app", "worktree", "add", "-q", "../open", "-b", "open")
        self.file("open/new.txt")
        plan = self.plan({"d": ("easy", "done"), "o": ("choice", "open")})
        self.assertEqual(self.warned(plan)["d"], "")
        self.assertIn("not committed", self.warned(plan)["o"])
        self.run_ticked(plan, "d")
        self.assertFalse((self.home / "done").exists())
        self.assertTrue((self.home / "open/new.txt").exists())
        self.git("app", "rev-parse", "done")

    def test_what_changed_since_the_page_stays(self):
        self.file("app/target/a.o")
        plan = self.plan({"t": ("easy", "app/target")})
        self.file("app/target/b.o")
        self.assertIn("changed since", self.run_ticked(plan, "t"))
        self.assertTrue((self.home / "app/target/a.o").exists())

    def test_kept_folders_links_and_the_home_folder_are_never_touched(self):
        outside = self.file("photos/a.jpg")
        self.file("kept/target/a.o")
        (self.home / "link").symlink_to(self.home / "photos")
        self.file(".cache/tool/x")
        (self.home / ".cache/tool/out").symlink_to(self.home / "photos")
        plan = self.plan({"k": ("quick", "kept/target"), "l": ("quick", "link"), "h": ("quick", "."), "c": ("quick", ".cache/tool")}, keep=["kept"])
        self.run_ticked(plan, "k", "l", "h", "c")
        self.assertTrue(outside.exists())
        self.assertTrue((self.home / "kept/target/a.o").exists())
        self.assertTrue((self.home / "link").is_symlink())
        self.assertFalse((self.home / ".cache/tool").exists())

    def test_ignored_data_and_own_work_in_a_repository_are_not_deleted(self):
        self.git("app", "worktree", "add", "-q", "../done", "-b", "done")
        self.file("done/scratch/results.db")
        self.file("app/scratch/handwritten.sh")
        self.git("app", "config", "status.showUntrackedFiles", "no")
        plan = self.plan({"w": ("easy", "done"), "s": ("quick", "app/scratch")})
        self.assertIn("git ignores", self.warned(plan)["w"])
        self.run_ticked(plan, "w", "s")
        self.assertEqual(self.trashed(), ["s-0-scratch", "w-0-done"])

    def test_a_wrong_quick_win_goes_to_the_trash_and_the_trash_stays(self):
        self.file("Documents/photos/a.jpg")
        self.file("work-notes/a.md")
        self.file(".Trash/old/a")
        plan = self.plan({"d": ("quick", "Documents/photos"), "n": ("quick", "work-notes"), "t": ("quick", ".Trash")})
        self.run_ticked(plan, "d", "n", "t")
        self.assertTrue((self.home / ".Trash/old/a").exists())
        self.assertEqual(self.trashed(), ["d-0-photos", "n-0-work-notes"])

    def test_kept_folders_hold_whatever_their_capitals_or_their_form(self):
        self.file("Records/target/a.o")
        for keep in ([str(self.home / "records")], ["$HOME/records"], ["records"]):
            plan = self.plan({"k": ("quick", "Records/target")})
            data = json.loads(plan.read_text())
            data["keep"] = keep
            plan.write_text(json.dumps(data))
            self.assertIn("kept" if keep == ["records"] else "you keep", self.run_ticked(plan, "k"))
        self.assertTrue((self.home / "Records/target/a.o").exists())

    def test_only_the_first_id_of_a_line_is_ticked_and_cmd_is_never_run(self):
        self.file("app/target/a.o")
        self.file(".npm/_cacache/x")
        plan = self.plan({"t": ("easy", "app/target"), "c": ("quick", ".npm/_cacache")})
        data = json.loads(plan.read_text())
        data["tiers"][0]["items"][0]["cmd"] = f"rm -rf {self.home}/.npm"
        plan.write_text(json.dumps(data))
        choices = self.file("work/choices.md", "- [x] t (1 GB) [id:t] - unlike [id:c]\n")
        self.act("run", plan, choices)
        self.assertFalse((self.home / "app/target").exists())
        self.assertTrue((self.home / ".npm/_cacache/x").exists())

    def test_a_folder_that_cannot_be_read_is_warned_and_the_rest_is_looked_at(self):
        self.file("app/target/a.o")
        locked = self.file(".cache/locked/x").parent
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o700)
        plan = self.plan({"l": ("quick", ".cache/locked"), "t": ("easy", "app/target")})
        self.assertIn("could not be read", self.warned(plan)["l"])
        self.run_ticked(plan, "t")
        self.assertFalse((self.home / "app/target").exists())

    def test_a_clone_with_submodules_is_warned(self):
        self.git(".", "clone", "-q", "app", "copy")
        (self.home / "copy/.git/modules").mkdir()
        plan = self.plan({"c": ("easy", "copy")})
        self.assertIn("submodules", self.warned(plan)["c"])

    def test_dry_run_changes_nothing_and_a_second_run_knows_what_is_gone(self):
        self.file("app/target/a.o")
        plan = self.plan({"t": ("easy", "app/target")})
        self.assertIn("would delete", self.run_ticked(plan, "t", extra=["--dry-run"]))
        self.assertTrue((self.home / "app/target").exists())
        self.run_ticked(plan, "t")
        self.assertIn("done before", self.run_ticked(plan, "t"))


if __name__ == "__main__":
    unittest.main()
