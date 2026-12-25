"""unhunk: take a piece out of your change; does any test notice?"""

import fnmatch
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

# -c hooksPath: nothing of the user's may run; literal pathspecs: "a[1].py" is a file name, not a glob.
GIT = ["git", "-c", "core.hooksPath=/dev/null", "--no-optional-locks", "--literal-pathspecs"]
LOCK_FILES = ("*.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum", "bun.lockb")


class CannotRun(Exception):
    """unhunk cannot give verdicts; exit code 2."""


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


def clean_env():
    """The environment without the GIT_* variables that would point git away from the directory it runs in."""
    listed = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True, check=True)
    drop = set(listed.stdout.split()) | {
        "GIT_NAMESPACE", "GIT_EXTERNAL_DIFF", "GIT_DIFF_OPTS", "GIT_QUARANTINE_PATH",
        "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
    }
    return {name: value for name, value in os.environ.items() if name not in drop}


def git(args, cwd, env=None, data=None):
    """Run git and return its stdout as bytes."""
    result = subprocess.run(GIT + args, cwd=cwd, env=env or clean_env(), input=data, capture_output=True)
    if result.returncode:
        message = result.stderr.decode(errors="replace").strip()
        raise CannotRun(f"git {args[0]} failed: {message}")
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


def file_hunks(root, base, snapshot, path, status, old_mode, old_oid, new_oid, split):
    """Hunks of one changed file, or a string saying why it has none."""
    patch = git(
        ["diff", "-U0", "--inter-hunk-context=0", "--no-renames", "--no-relative", "--no-ext-diff",
         "--no-textconv", "--no-color", base, snapshot, "--", path],
        root,
    )
    headers = re.findall(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", patch, re.MULTILINE)
    if not headers:
        is_binary = re.search(rb"^(Binary files |GIT binary patch)", patch, re.MULTILINE)
        return "binary file" if is_binary else "no lines changed (empty file)"
    old = split_lines(git(["cat-file", "blob", old_oid], root)) if status != "A" else []
    new = split_lines(git(["cat-file", "blob", new_oid], root)) if status != "D" else []
    hunks = []
    for header in headers:
        old_line, old_count, new_line, new_count = (int(number) if number else 1 for number in header)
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
        found = file_hunks(root, base, snapshot, path, status, old_mode, old_oid, new_oid, split)
        if isinstance(found, str):
            skipped.append((path, found))
            continue
        for hunk in found:
            if any(line.strip() for line in hunk.removed + hunk.added):
                hunks.append(hunk)
            else:
                skipped.append((f"{path}:{hunk.line}", "only blank lines"))
    return hunks, skipped
