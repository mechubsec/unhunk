"""Finding the change and cutting it into hunks."""

import unittest

from tests.repo import RepoTest

import unhunk


class HunkTest(RepoTest):
    def find(self, **options):
        root = str(self.root)
        snapshot = unhunk.take_snapshot(root, str(self.tmp))
        return unhunk.find_hunks(root, unhunk.resolve_base(root, "HEAD"), snapshot, **options)

    def reverted(self, hunks, path):
        """Apply every hunk of one file backwards, last first."""
        lines = unhunk.split_lines((self.root / path).read_bytes())
        for hunk in sorted((h for h in hunks if h.path == path), key=lambda h: -h.new_start):
            lines[hunk.new_start:hunk.new_start + hunk.new_count] = hunk.removed
        return b"".join(lines)

    def test_reversing_every_hunk_gives_the_base_bytes(self):
        cases = {
            "modified": (b"a\nb\nc\nd\ne\nf\n", b"a\nB\nc\nd\nE\nf\n"),
            "added_lines": (b"a\nb\n", b"z\na\nm\nb\ny\n"),
            "deleted_lines": (b"a\nb\nc\nd\ne\n", b"b\nd\n"),
            "no_final_newline": (b"a\nb", b"a\nB"),
            "newline_added": (b"a\nb", b"a\nb\n"),
            "newline_dropped": (b"a\nb\n", b"a\nb"),
            "appended_without_newline": (b"a", b"a\nb"),
            "crlf": (b"a\r\nb\r\nc\r\n", b"a\r\nB\r\nc\r\n"),
            "latin1": (b"caf\xe9\nx\n", b"caf\xe8\nx\n"),
            "lone_cr_and_formfeed": (b"a\rb\x0cc\nd\n", b"a\rb\x0cc\nD\n"),
            "dir with space/n\xe4me [1].py": (b"x = 1\n", b"x = 2\n"),
        }
        self.commit({path: old for path, (old, _new) in cases.items()})
        for path, (_old, new) in cases.items():
            self.write(path, new)
        hunks, skipped = self.find()
        self.assertEqual(skipped, [])
        for path, (old, _new) in cases.items():
            with self.subTest(path):
                self.assertEqual(self.reverted(hunks, path), old)
        self.assertEqual([h.line for h in hunks if h.path == "modified"], [2, 5])

    def test_user_diff_config_does_not_merge_hunks(self):
        self.commit({"a.py": "1\n2\n3\n"})
        self.git("config", "diff.interHunkContext", "5")
        self.write("a.py", "one\n2\nthree\n")
        self.assertEqual([h.line for h in self.find()[0]], [1, 3])

    def test_skips_are_listed_with_reasons(self):
        self.commit({"mode.sh": "x\n", "blank.py": "a\nb\n"})
        (self.root / "mode.sh").chmod(0o755)
        self.write("blank.py", "a\n\nb\n")
        self.write("image.bin", b"\0\1\2")
        (self.root / "link").symlink_to("mode.sh")
        for path in ("tests/a.py", "pkg/x_test.go", "w.spec.js", "README.md", "yarn.lock", "empty.py", "gen/out.py"):
            self.write(path, "" if path == "empty.py" else "x\n")
        self.git("add", "-A")
        hunks, skipped = self.find(excludes=["gen/*"])
        self.assertEqual(hunks, [])
        self.assertEqual(dict(skipped), {
            "mode.sh": "mode change only", "blank.py:2": "only blank lines", "image.bin": "binary file",
            "link": "symlink", "tests/a.py": "test file", "pkg/x_test.go": "test file",
            "w.spec.js": "test file", "README.md": "docs", "yarn.lock": "lock file",
            "empty.py": "no lines changed (empty file)", "gen/out.py": "excluded",
        })
        self.assertIn("README.md", [h.path for h in self.find(include_all=True)[0]])

    def test_split_cuts_only_at_top_level_blank_lines(self):
        block = b"def f():\n    a = 1\n\n    return a\n\n\ndef g():\n    pass\n".splitlines(True)
        self.assertEqual(unhunk.split_added(block), [(0, 6), (6, 2)])


if __name__ == "__main__":
    unittest.main()
