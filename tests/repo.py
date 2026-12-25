"""Helpers: throwaway git repositories, isolated from the machine's git config."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

UNHUNK = str(Path(__file__).resolve().parents[1] / "unhunk.py")
sys.path.insert(0, os.path.dirname(UNHUNK))

ISOLATED = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


class RepoTest(unittest.TestCase):
    """Each test gets an empty repository in self.root and a private TMPDIR in self.tmp."""

    def setUp(self):
        base = Path(tempfile.mkdtemp(prefix="unhunk-test-"))
        self.addCleanup(shutil.rmtree, base, True)
        self.root, self.tmp = base / "repo", base / "tmp"
        self.root.mkdir()
        self.tmp.mkdir()
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        os.environ.update(ISOLATED, TMPDIR=str(self.tmp))
        for name in ("NO_COLOR", "PYTHONPATH"):
            os.environ.pop(name, None)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True).stdout

    def write(self, path, content):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)

    def commit(self, files=()):
        for path, content in dict(files).items():
            self.write(path, content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
