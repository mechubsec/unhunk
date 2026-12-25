"""unhunk: take a piece out of your change; does any test notice?"""

import argparse
import fnmatch
import functools
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

# -c hooksPath: nothing of the user's may run; literal pathspecs: "a[1].py" is a file name, not a glob.
GIT = ["git", "-c", "core.hooksPath=/dev/null", "--no-optional-locks", "--literal-pathspecs"]
LOCK_FILES = ("*.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum", "bun.lockb")


# Signal numbers received. A list, because appending needs no lock inside a signal handler.
STOP = []


class CannotRun(Exception):
    """unhunk cannot give verdicts; exit code 2."""


class Stopped(Exception):
    """A signal asked us to stop."""


class Unremovable(Exception):
    """This hunk cannot be taken out of the copy, so it gets no verdict."""


@dataclass
class Hunk:
    """One removable piece of the change. Offsets count lines from 0."""

    path: str
    line: int
    status: str  # A, D or M
    old_mode: str
    old_oid: str
    new_start: int
    new_count: int
    old_start: int
    old_count: int
    removed: list
    added: list
    whole: bool  # removing it deletes a new file, or restores a deleted one
    verdict: str = ""
    seconds: float = 0.0


@functools.cache
def repository_variables():
    """Names of the GIT_* variables that would point git away from the directory it runs in."""
    listed = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True)
    return frozenset(listed.stdout.split()) | {
        "GIT_NAMESPACE", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS", "GIT_QUARANTINE_PATH",
        "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
    }


def clean_env():
    """The environment without those variables."""
    return {name: value for name, value in os.environ.items() if name not in repository_variables()}


def git(args, cwd, env=None, data=None):
    """Run git and return its stdout as bytes."""
    result = subprocess.run(GIT + args, cwd=cwd, env=env or clean_env(), input=data, capture_output=True)
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        command = next(word for word in args if word[0] != "-" and "=" not in word)
        raise CannotRun(f"git {command} failed: {message}")
    return result.stdout


def rev_parse(root, rev):
    """Commit id of rev, or None."""
    result = subprocess.run(
        GIT + ["rev-parse", "--verify", "-q", "--end-of-options", f"{rev}^{{commit}}"],
        cwd=root, env=clean_env(), capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def resolve_base(root, rev):
    """The commit to compare against: rev, else the merge-base of HEAD and the default branch."""
    if not rev_parse(root, "HEAD"):
        raise CannotRun("this repository has no commits yet")
    if rev:
        commit = rev_parse(root, rev)
        if not commit:
            raise CannotRun(f"--base {rev}: not a commit")
        return commit
    for branch in ("refs/remotes/origin/HEAD", "refs/heads/main", "refs/heads/master"):
        if rev_parse(root, branch):
            return git(["merge-base", "HEAD", branch], root).decode().strip()
    raise CannotRun("no default branch found (origin/HEAD, main or master); pass --base REV")


def take_snapshot(root, scratch):
    """A commit holding the tracked files as they are now, staged and unstaged edits included."""
    env = clean_env()
    index = os.path.join(root, os.fsdecode(git(["rev-parse", "--git-path", "index"], root).rstrip(b"\n")))
    if os.path.exists(index):
        # stash create refreshes the index, so give it a copy. copy2 keeps the mtime that git
        # relies on to spot same-size edits.
        env["GIT_INDEX_FILE"] = shutil.copy2(index, os.path.join(scratch, "index"))
    identity = ["-c", "user.name=unhunk", "-c", "user.email=unhunk@localhost"]
    stash = git(identity + ["stash", "create"], root, env=env).decode().strip()
    return stash or rev_parse(root, "HEAD")


def skip_reason(path, excludes, include_all):
    """Why this path is not tested, or None."""
    if any(fnmatch.fnmatchcase(path, pattern) for pattern in excludes):
        return "excluded"
    if include_all:
        return None
    *directories, name = path.split("/")
    in_test_directory = {"tests", "test", "__tests__", "spec"} & set(directories)
    if in_test_directory or any(fnmatch.fnmatchcase(name, p) for p in ("test_*.*", "*_test.*", "*.test.*", "*.spec.*")):
        return "test file"
    if name.endswith((".md", ".rst", ".txt")) or name.startswith("LICENSE"):
        return "docs"
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in LOCK_FILES):
        return "lock file"
    return None


def split_lines(blob):
    """Lines with their endings. Only \\n ends a line, as in git."""
    return re.findall(rb"[^\n]*\n|[^\n]+", blob)


def split_added(lines):
    """Cut an added block at blank lines followed by a line indented no deeper than its first line.

    Returns (offset, length) pairs that cover the block.
    """
    def indent(line):
        return len(line) - len(line.lstrip(b" \t"))

    first = next((indent(line) for line in lines if line.strip()), 0)
    cuts = [0]
    seen_text = False
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        if seen_text and not lines[i - 1].strip() and indent(line) <= first:
            cuts.append(i)
        seen_text = True
    return [(start, end - start) for start, end in zip(cuts, cuts[1:] + [len(lines)])]


def file_hunks(root, path, status, old_mode, old_oid, new_oid, split):
    """Hunks of one changed file, or a string saying why it has none."""
    old_blob = git(["cat-file", "blob", old_oid], root) if status != "A" else b""
    new_blob = git(["cat-file", "blob", new_oid], root) if status != "D" else b""
    if b"\0" in old_blob[:8000] or b"\0" in new_blob[:8000]:  # git's own test for binary
        return "binary file"
    old, new = split_lines(old_blob), split_lines(new_blob)
    if status == "M":
        # Blob against blob: a path given to git diff would also match a directory of that name.
        patch = git(
            ["diff", "-U0", "--inter-hunk-context=0", "--no-ext-diff", "--no-textconv", "--no-color",
             old_oid, new_oid],
            root,
        )
        headers = [
            tuple(int(number) if number else 1 for number in header)
            for header in re.findall(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE)
        ]
    elif old or new:  # a new or deleted file is one hunk
        headers = [(int(bool(old)), len(old), int(bool(new)), len(new))]
    else:
        headers = []
    if not headers:
        return "no lines changed (empty file)"
    hunks = []
    for old_line, old_count, new_line, new_count in headers:
        # With a count of 0, git names the line *after which* the other side's lines belong.
        old_start = old_line - 1 if old_count else old_line
        new_start = new_line - 1 if new_count else new_line
        pieces = [(0, new_count)]
        if split and not old_count and new_count:
            pieces = split_added(new[new_start:new_start + new_count])
        for offset, length in pieces:
            start = new_start + offset
            hunks.append(Hunk(
                path=path, line=max(1, start + 1 if length else start), status=status,
                old_mode=old_mode, old_oid=old_oid,
                new_start=start, new_count=length, old_start=old_start, old_count=old_count,
                removed=old[old_start:old_start + old_count], added=new[start:start + length],
                whole=status != "M" and len(pieces) == 1,
            ))
    return hunks


def find_hunks(root, base, snapshot, excludes=(), include_all=False, split=False):
    """The testable hunks of base..snapshot, and what was left out as (path, reason) pairs."""
    raw = git(
        ["diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--no-relative", "--ignore-submodules=none",
         base, snapshot],
        root,
    ).split(b"\0")
    hunks, skipped = [], []
    for info, name in zip(raw[::2], raw[1::2]):
        old_mode, new_mode, old_oid, new_oid, status = info.decode().lstrip(":").split()
        path = os.fsdecode(name)
        reason = skip_reason(path, excludes, include_all)
        if not reason and "160000" in (old_mode, new_mode):
            reason = "submodule"
        if not reason and "120000" in (old_mode, new_mode):
            reason = "symlink"
        if not reason and status == "M" and old_oid == new_oid:
            reason = "mode change only"
        if reason:
            skipped.append((path, reason))
            continue
        found = file_hunks(root, path, status, old_mode, old_oid, new_oid, split)
        if isinstance(found, str):
            skipped.append((path, found))
            continue
        for hunk in found:
            if any(line.strip() for line in hunk.removed + hunk.added):
                hunks.append(hunk)
            else:
                skipped.append((f"{path}:{hunk.line}", "only blank lines"))
    return hunks, skipped


def run_command(argv, cwd, env, log, timeout):
    """Run argv in its own process group. Returns the exit code, or None on timeout."""
    if STOP:
        raise Stopped
    with open(log, "wb") as output:
        try:
            process = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.STDOUT, start_new_session=True,
            )
        except (FileNotFoundError, PermissionError) as error:
            # A real outcome (the hunk may be the command itself). Other OSErrors are not a verdict.
            output.write(f"{error}\n".encode())
            return 127
        deadline = time.monotonic() + timeout if timeout else None
        try:
            while True:
                if STOP:
                    raise Stopped
                try:
                    return process.wait(0.05)
                except subprocess.TimeoutExpired:
                    if deadline and time.monotonic() > deadline:
                        return None
        finally:
            # Always, so that nothing a run started is still alive during the next one.
            # shortcut: a child that calls setsid() escapes; use cgroups if that ever matters.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()


def tail(log, count=20):
    """The last lines of a log file."""
    with open(log, "rb") as handle:
        handle.seek(max(0, os.path.getsize(log) - 20000))
        return "\n".join(handle.read().decode(errors="replace").splitlines()[-count:])


class Copy:
    """A private clone of the repository at the snapshot. Nothing here writes to the user's checkout."""

    def __init__(self, directory, log, root, snapshot, prefix):
        self.directory, self.log, self.root, self.snapshot = directory, log, root, snapshot
        self.cwd = os.path.normpath(os.path.join(directory, prefix))
        self.setup_files = {}
        self.last_path = None
        self.env = clean_env()
        self.env.update(UNHUNK_SOURCE=root, PYTHONDONTWRITEBYTECODE="1", PWD=self.cwd)
        self.env.pop("OLDPWD", None)
        self.remapped = False
        # An absolute PYTHONPATH into the checkout would import the user's files, not the copy's.
        # Ignored directories move too: a baseline that then fails is better than testing the checkout.
        if self.env.get("PYTHONPATH"):
            entries = self.env["PYTHONPATH"].split(os.pathsep)
            moved = [self.in_copy(entry) or entry for entry in entries]
            self.remapped = moved != entries
            self.env["PYTHONPATH"] = os.pathsep.join(moved)

    def in_copy(self, path):
        """Where an absolute path into the checkout would be inside the copy, else None."""
        if not os.path.isabs(path):
            return None
        relative = os.path.relpath(os.path.realpath(path), self.root)
        if relative == os.pardir or relative.startswith(os.pardir + os.sep):
            return None
        return os.path.normpath(os.path.join(self.directory, relative))

    def git(self, *args, data=None):
        # --git-dir and --work-tree: never let discovery walk up into some other repository.
        where = [f"--git-dir={self.directory}/.git", f"--work-tree={self.directory}"]
        return git(where + list(args), self.directory, data=data)

    def create(self):
        """Clone and check out the snapshot."""
        git(["clone", "-q", "--shared", "--no-checkout", "--origin", "origin", self.root, self.directory], self.root)
        try:
            self.git("cat-file", "-e", self.snapshot)
        except CannotRun:  # a shallow source repository is copied, not shared
            self.git("fetch", "-q", "origin", self.snapshot)
        # So that a test which runs `git push` cannot reach the user's repository.
        self.git("remote", "remove", "origin")
        self.git("checkout", "-q", "--detach", self.snapshot)
        if not os.path.isdir(self.cwd):
            raise CannotRun("the directory you are in has no tracked files, so the copy does not have it")

    def setup(self, command, timeout):
        """Run --setup, then remember what it made so that reset() keeps it."""
        if not command:
            return
        code = run_command(["/bin/sh", "-c", command], self.cwd, self.env, self.log, timeout)
        if code != 0:
            raise CannotRun(f"--setup failed in the copy:\n{tail(self.log)}")
        made = self.git("ls-files", "-z", "--others", "--exclude-standard", "--directory").split(b"\0")
        # git clean would delete these; a `node_modules/` ignore rule does not cover a symlink.
        os.makedirs(os.path.join(self.directory, ".git", "info"), exist_ok=True)
        with open(os.path.join(self.directory, ".git", "info", "exclude"), "ab") as exclude:
            for name in filter(None, made):
                exclude.write(b"\n/" + re.sub(rb"([\\*?\[\] ])", rb"\\\1", name) + b"\n")
        for name in filter(None, self.git("diff", "--name-only", "-z", "--no-relative").split(b"\0")):
            target = os.path.join(self.directory, os.fsdecode(name))
            if os.path.isfile(target) and not os.path.islink(target):
                with open(target, "rb") as handle:
                    self.setup_files[target] = handle.read()

    def purge_bytecode(self, path):
        """Stale .pyc files are matched by mtime in seconds and size, which an edit here can keep."""
        directory, name = os.path.split(os.path.join(self.directory, path))
        cache = os.path.join(directory, "__pycache__")
        if not name.endswith(".py") or not os.path.isdir(cache):
            return
        for compiled in os.listdir(cache):
            if compiled.startswith(name[:-2]) and compiled.endswith(".pyc"):
                os.unlink(os.path.join(cache, compiled))

    def reset(self):
        """Back to the snapshot plus whatever --setup did. Ignored build caches stay."""
        # Delete the file that was edited: git clean leaves a restored file that now matches .gitignore.
        if self.last_path:
            target = os.path.join(self.directory, self.last_path)
            if self.inside(target) and (os.path.isfile(target) or os.path.islink(target)):
                os.unlink(target)
        self.git("reset", "-q", "--hard", self.snapshot)
        self.git("clean", "-qfd")
        for target, content in self.setup_files.items():
            with open(target, "wb") as handle:
                handle.write(content)
        if self.last_path:
            self.purge_bytecode(self.last_path)
            self.last_path = None

    def inside(self, target):
        """True when the target's directory, symlinks resolved, is in the copy."""
        copy = os.path.realpath(self.directory)
        return os.path.commonpath([os.path.realpath(os.path.dirname(target)), copy]) == copy

    def remove(self, hunk):
        """Take one hunk out of the copy."""
        target = os.path.join(self.directory, hunk.path)
        # Never write anywhere but a plain path inside the copy.
        if not self.inside(target) or os.path.islink(target) or os.path.isdir(target):
            raise Unremovable("cannot remove: the path is a symlink, a directory or leads outside the copy")
        if hunk.status == "D" and os.path.lexists(target):
            raise Unremovable("cannot restore: something in the copy already has that path")
        self.last_path = hunk.path
        self.purge_bytecode(hunk.path)
        if hunk.whole and hunk.status == "A":
            os.unlink(target)
            parent = os.path.dirname(target)
            while parent not in (self.directory, self.cwd) and not os.listdir(parent):
                os.rmdir(parent)
                parent = os.path.dirname(parent)
            return
        if hunk.status == "D":
            content = self.git("cat-file", "blob", hunk.old_oid)
        else:
            lines = split_lines(self.git("cat-file", "blob", f"{self.snapshot}:{hunk.path}"))
            lines[hunk.new_start:hunk.new_start + hunk.new_count] = hunk.removed
            content = b"".join(lines)
        # Through the checkout filters, so that eol and similar attributes apply as they did to the file.
        oid = self.git("hash-object", "-w", "--no-filters", "--stdin", data=content).decode().strip()
        content = self.git("cat-file", "--filters", f"--path={hunk.path}", oid)
        if os.path.exists(target):
            with open(target, "rb") as handle:
                if handle.read() == content:
                    raise Unremovable("removing it does not change the checked-out file")
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        except (FileExistsError, NotADirectoryError):
            raise Unremovable("cannot restore: a file is where its directory was") from None
        with open(target, "wb") as handle:
            handle.write(content)
        if hunk.status == "D" and hunk.old_mode == "100755":
            os.chmod(target, 0o755)

    def check(self, build, command, timeout):
        """Build and test the copy as it is. Returns a verdict."""
        if build:
            code = run_command(["/bin/sh", "-c", build], self.cwd, self.env, self.log, timeout)
            if code != 0:
                return "timed out" if code is None else "did not build"
        code = run_command(command, self.cwd, self.env, self.log, timeout)
        if code is None:
            return "timed out"
        return "UNNOTICED" if code == 0 else "noticed"
