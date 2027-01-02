"""The fixed rules of disk-cleanup: what may be deleted for good, and what only goes to the Trash.

Usage: python3 act.py look plan.json                 note how each item's paths are now, and warn where something can't be made again
       python3 act.py run plan.json choices.md       act on the ticked items only; --also ID adds one that a note approved, --dry-run changes nothing
"""

import fnmatch
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

# Deleted for good only if git ignores them. Anything else that is ignored may be someone's data.
BUILD = {"node_modules", "target", ".venv", "venv", "build", "dist", ".next", "__pycache__"}
# A person's own folders: nothing in them is deleted for good.
OWN = ("documents", "desktop", "pictures", "movies", "music")
SECRET = (".env", ".env.*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*")


def git(folder, *args):
    # Without the optional locks git status leaves the index as it is, and a look changes nothing.
    done = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    return done.stdout.strip() if done.returncode == 0 else None


def refusal(path, keep):
    """Why this path is never touched, or None."""
    home = pathlib.Path.home().resolve()
    if not path.is_absolute() or ".." in path.parts:
        return "not a full path"
    if path.is_symlink() or path.parent.resolve() != path.parent:
        return "a link, which is never followed"
    # The Mac's disk does not tell capitals apart, so neither does this.
    mine, top = folded(path), folded(home)
    if top[:len(mine)] == mine or mine[:-1] == top and mine[-1] in (*OWN, "library"):
        return "too much at once"
    if mine[:len(top) + 1] == (*top, ".trash"):
        return "the Trash is yours to empty"
    for entry in keep:
        kept = pathlib.Path(os.path.expandvars(entry)).expanduser()
        if not kept.is_absolute():
            return f"the kept folder {entry} is not a full path"
        for other in (folded(kept), folded(kept.resolve())):
            if mine[:len(other)] == other or other[:len(mine)] == mine:
                return f"you keep {kept}"
    return None


def folded(path):
    return tuple(part.casefold() for part in path.parts)


def cache(path):
    """Whether the place itself says that its program makes it again."""
    names = folded(path)
    below = names[len(folded(pathlib.Path.home().resolve())):]
    return not (below and below[0] in OWN) and any("cache" in n or n == "deriveddata" for n in names)


def walk(path):
    """The state of everything below a path, and what in it needs care. Links are not followed."""
    files, size, newest, secrets, repos = 0, 0, 0, [], []
    todo = [path]
    while todo:
        here = todo.pop()
        stat = here.lstat()
        newest = max(newest, stat.st_mtime_ns)
        if here.name == ".git":
            repos.append(here.parent)
        if here.is_dir() and not here.is_symlink():
            todo += here.iterdir()  # an unreadable folder raises, and then nothing is deleted
            continue
        files, size = files + 1, size + stat.st_size
        if any(fnmatch.fnmatch(here.name, p) for p in SECRET):
            secrets.append(here.name)
    heads = sorted((git(r, "rev-parse", "HEAD") or "") for r in repos)
    return {"files": files, "bytes": size, "newest": newest, "heads": heads}, sorted(set(secrets)), repos


def only_here(repo):
    """What of a checkout would be gone with it."""
    why = []
    if git(repo, "status", "--porcelain", "--untracked-files=all"):
        why.append("changes that are not committed")
    for line in (git(repo, "status", "--porcelain", "--ignored", "--untracked-files=normal") or "").splitlines():
        name = pathlib.PurePath(line[3:].strip('"')).name
        if line.startswith("!!") and name not in BUILD | {".DS_Store"}:
            why.append(f"{name}, which git ignores and does not keep")
    if (repo / ".git").is_dir():  # a clone: its branches and stashes go with it
        if (repo / ".git" / "modules").exists():
            why.append("submodules, which may hold work of their own")
        commits = git(repo, "rev-list", "--count", "--branches", "HEAD", "--not", "--remotes")
        if commits != "0":
            why.append(f"{commits or 'some'} commits that are only in this copy")
        if git(repo, "stash", "list"):
            why.append("a stash")
        if len((git(repo, "worktree", "list") or "").splitlines()) > 1:
            why.append("worktrees that hang on it")
    elif git(repo, "symbolic-ref", "-q", "HEAD") is None and not git(repo, "branch", "--all", "--contains", "HEAD", "--format=%(refname)", "--list", "*/*"):
        why.append("a detached commit that may be on no branch")
    return why


def judge(path, tier):
    """(how it goes, the state, the warnings). How is "delete", "worktree" or "trash"."""
    state, secrets, repos = walk(path)
    warn = [f"{name} can't be made again" for name in secrets]
    for repo in repos:
        warn += only_here(repo)
    if warn:
        return "trash", state, warn
    if path in repos:
        return ("worktree" if (path / ".git").is_file() else "delete"), state, []
    top = git(path if path.is_dir() else path.parent, "rev-parse", "--show-toplevel")
    if top and pathlib.Path(top).resolve() != pathlib.Path.home().resolve():
        build = path.name in BUILD and git(top, "ls-files", "--", str(path)) == "" and git(top, "check-ignore", "-q", str(path)) is not None
        if build:
            return "delete", state, []
        return "trash", state, ["in no git"] if git(top, "ls-files", "--", str(path)) == "" else ["in a repository, and not build output"]
    if tier == "quick" and cache(path):
        return "delete", state, []
    return "trash", state, ["in no git"]


def items(plan):
    return [(tier["id"], item) for tier in plan["tiers"] for item in tier["items"]]


def look(plan_file):
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    for tier, item in items(plan):
        item.pop("warn", None)
        item.pop("look", None)
        if tier == "risky" or not item.get("paths"):
            continue
        seen, warn = {}, []
        for name in item["paths"]:
            path = pathlib.Path(name).expanduser()
            no = refusal(path, plan.get("keep", []))
            if no or not path.exists():
                warn.append(no or "not there")
                continue
            try:
                how, state, why = judge(path, tier)
            except OSError as error:
                warn.append(f"could not be read ({error.strerror})")
                continue
            seen[name] = {"how": how, **state}
            warn += why
        item["look"] = seen
        if warn:
            item["warn"] = "; ".join(dict.fromkeys(warn)) + ". It goes to the Trash, if at all."
    plan_file.write_text(json.dumps(plan, indent=1), encoding="utf-8")
    print(f"looked at {len(items(plan))} items, {sum('warn' in i for _, i in items(plan))} with a warning")


def run(plan_file, choices, also, dry):
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    ticked = set(re.findall(r"^- \[x\] (?:(?!\[id:).)*\[id:([^\]]+)\]", choices.read_text(encoding="utf-8"), re.M)) | set(also)
    record = plan_file.with_name("done.jsonl")
    done = {json.loads(line)["path"] for line in record.read_text().splitlines()} if record.exists() else set()
    trash = pathlib.Path.home() / ".Trash" / time.strftime("cleanup-%Y-%m-%d-%H%M%S")
    known = {item["id"] for tier, item in items(plan) if tier != "risky"}
    for unknown in sorted(ticked - known):
        print(f"skipped {unknown}: not an item that can be ticked")
    for tier, item in items(plan):
        if item["id"] not in ticked & known:
            continue
        if not item.get("paths"):
            print(f"yours to do, {item['id']}: {item.get('cmd', 'see the page')}")
            continue
        for number, name in enumerate(item["paths"]):
            path = pathlib.Path(name).expanduser()
            seen = item.get("look", {}).get(name)
            no = refusal(path, plan.get("keep", []))
            if str(path) in done and not path.exists():
                print(f"done before: {path}")
                continue
            if no or not seen or not path.exists():
                print(f"skipped {path}: {no or ('not looked at' if not seen else 'not there')}")
                continue
            try:
                how, state, _ = judge(path, tier)
                if {"how": how, **state} != seen:
                    print(f"skipped {path}: it changed since the page was made")
                    continue
                if dry:
                    print(f"would {'move to the Trash' if how == 'trash' else 'delete'}: {path}")
                    continue
                if how == "trash":
                    trash.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(path), str(trash / f"{item['id']}-{number}-{path.name}"))
                elif how == "worktree":
                    main = pathlib.Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                    subprocess.run(["git", "--git-dir", str(main), "worktree", "remove", str(path)], check=True)
                elif path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except (OSError, subprocess.CalledProcessError) as error:
                print(f"failed {path}: {error}")
                continue
            with record.open("a", encoding="utf-8") as log:
                log.write(json.dumps({"id": item["id"], "path": str(path), "how": how, "at": time.strftime("%F %T")}) + "\n")
            print(f"{'in the Trash' if how == 'trash' else 'gone'}: {path}")


if __name__ == "__main__":
    args = sys.argv[1:]
    dry = "--dry-run" in args
    also = [args[i + 1] for i, a in enumerate(args) if a == "--also"]
    rest = [a for i, a in enumerate(args) if not a.startswith("--") and (i == 0 or args[i - 1] != "--also")]
    if rest[:1] == ["look"] and len(rest) == 2:
        look(pathlib.Path(rest[1]))
    elif rest[:1] == ["run"] and len(rest) == 3:
        run(pathlib.Path(rest[1]), pathlib.Path(rest[2]), also, dry)
    else:
        sys.exit(__doc__)
