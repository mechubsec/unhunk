"""The guarantees: the checkout is untouched, nothing is left behind, no run affects another."""

import os
import signal
import subprocess
import time
import unittest

from tests.repo import UNHUNK
from tests.test_run import CALC, CALC_NEW, CHECK_DOUBLE, PY, CommandTest

def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


class SafetyTest(CommandTest):
    def state(self):
        status = self.git("status", "--porcelain")  # first: it may rewrite the index read below
        files = {}
        for directory, names, filenames in os.walk(self.root):
            for name in filenames + [n for n in names if os.path.islink(os.path.join(directory, n))]:
                path = os.path.join(directory, name)
                if os.path.islink(path):
                    files[path] = os.readlink(path)
                    continue
                if "/.git/objects/" in path:  # `git stash create` adds objects, never refs
                    continue
                with open(path, "rb") as handle:
                    files[path] = (handle.read(), os.stat(path).st_mode)
        return files, status, self.git("for-each-ref"), self.git("stash", "list")

    def test_staged_unstaged_committed_and_checkout_untouched(self):
        self.commit({"a.py": "a = 1\n", "b.py": "b = 1\n", "c.py": "c = 1\n",
                     "check.py": "from a import a\nfrom b import b\nfrom c import c\nassert (a, b, c) == (2, 2, 2)\n",
                     ".gitignore": "ignored.txt\n"})
        self.git("checkout", "-q", "-b", "feature")
        self.write("a.py", "a = 0\n")
        self.git("stash")
        self.commit({"a.py": "a = 2\n"})
        self.write("b.py", "b = 2\n")
        self.git("add", "b.py")
        self.write("c.py", "c = 2\n")
        self.write("untracked.py", "u\n")
        self.write("ignored.txt", "i\n")
        os.utime(self.root / "check.py", (1, 1))  # stat-dirty, so a careless git call rewrites the index
        before = self.state()
        index = (self.root / ".git/index").read_bytes()
        result, report = self.report()
        self.assertEqual((self.root / ".git/index").read_bytes(), index)
        self.assertEqual(self.state(), before)
        self.assertEqual([(h["path"], h["verdict"]) for h in report["hunks"]],
                         [("a.py", "noticed"), ("b.py", "noticed"), ("c.py", "noticed")])
        self.assertIn("untracked files are not included; `git add` includes them", result.stderr)

    def test_failing_baseline_exits_2(self):
        self.commit({"a.py": "a = 1\n", ".gitignore": "dep.py\n", "check.py": "import dep\n", "dep.py": ""})
        self.write("a.py", "a = 2\n")
        result = self.unhunk()
        self.assertEqual(result.returncode, 2)
        for expected in ("do not pass on the unmodified copy", "No module named 'dep'", "--setup", "Ignored files"):
            self.assertIn(expected, result.stderr)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_empty_diff_exits_2(self):
        self.commit({"check.py": ""})
        result = self.unhunk()
        self.assertEqual(result.returncode, 2)
        self.assertIn("--base HEAD~1", result.stderr)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_timeout_kills_grandchildren(self):
        pidfile = self.tmp.parent / "pid"
        self.commit({"slow.py": "SLOW = False\n", "check.py": (
            "import subprocess, sys, time\nfrom slow import SLOW\n"
            "if SLOW is False:\n"
            "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"    open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
            "    time.sleep(60)\n")})
        self.write("slow.py", "SLOW = True\n")
        code, verdicts = self.verdicts("--timeout", "1")
        self.assertEqual((code, verdicts), (0, {"slow.py:1": "timed out"}))
        self.assertFalse(alive(int(pidfile.read_text())))

    def test_git_variables_and_global_hooks(self):
        self.commit({"calc.py": CALC, "check.py": CHECK_DOUBLE})
        self.write("calc.py", CALC_NEW)
        hooks = self.tmp.parent / "hooks"
        hooks.mkdir()
        for name in ("post-checkout", "post-index-change", "reference-transaction"):
            (hooks / name).write_text("#!/bin/sh\nexit 1\n")
            (hooks / name).chmod(0o755)
        config = self.tmp.parent / "gitconfig"
        config.write_text(f"[core]\n\thooksPath = {hooks}\n")
        env = {"GIT_DIR": str(self.root / ".git"), "GIT_INDEX_FILE": str(self.root / ".git/index"),
               "GIT_WORK_TREE": str(self.root), "GIT_CONFIG_GLOBAL": str(config)}
        before = self.state()
        self.assertEqual(self.verdicts(env=env), (1, {"calc.py:2": "noticed", "calc.py:6": "UNNOTICED"}))
        self.assertEqual(self.state(), before)

    def test_absolute_pythonpath_into_the_checkout_is_moved_to_the_copy(self):
        self.commit({"src/calc.py": CALC, "check.py": CHECK_DOUBLE})
        self.write("src/calc.py", CALC_NEW)
        _code, verdicts = self.verdicts(env={"PYTHONPATH": str(self.root / "src")})
        self.assertEqual(verdicts["src/calc.py:2"], "noticed")

    def test_setup_output_survives_between_hunks(self):
        """A `deps/` ignore rule does not cover a symlink named deps, so git clean would delete it."""
        dependency = self.tmp.parent / "deps"
        dependency.mkdir()
        (dependency / "lib.py").write_text("")
        self.commit({".gitignore": "deps/\n", "m.py": "v = 0\n", "n.py": "w = 0\n", "gen.txt": "tracked\n",
                     "check.py": ("import os\nimport deps.lib\nassert os.path.isdir('out')\n"
                                  "assert open('gen.txt').read() == 'made\\n'\n")})
        self.write("m.py", "v = 1\n")
        self.write("n.py", "w = 1\n")
        setup = f"ln -s {dependency} deps && mkdir 'out' && echo made > gen.txt"
        self.assertEqual(self.verdicts("--setup", setup),
                         (1, {"m.py:1": "UNNOTICED", "n.py:1": "UNNOTICED"}))
        self.assertEqual(os.listdir(dependency), ["lib.py"])

    def test_leftover_state_is_not_reported_as_a_clean_result(self):
        self.commit({".gitignore": "cache\n", "m.py": "v = 0\n",
                     "check.py": "import os\nassert not os.path.exists('cache')\nopen('cache', 'w')\n"})
        self.write("m.py", "v = 1\n")
        result, report = self.report()
        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot be trusted", result.stderr)

    def test_restored_file_that_is_now_ignored_does_not_leak_into_later_runs(self):
        self.commit({"gen.cfg": "old\n", "z.py": "v = 0\n",
                     "check.py": "import os\nassert not os.path.exists('gen.cfg')\n"})
        (self.root / "gen.cfg").unlink()
        self.write(".gitignore", "gen.cfg\n")
        self.write("z.py", "v = 1\n")
        self.git("add", "-A")
        self.assertEqual(self.verdicts()[1],
                         {".gitignore:1": "UNNOTICED", "gen.cfg:1": "noticed", "z.py:1": "UNNOTICED"})

    def test_restored_directory_that_is_now_ignored_does_not_leak_into_later_runs(self):
        self.commit({"build/deep/old.py": "old\n", "z.py": "v = 0\n",
                     "check.py": "import os\nassert not os.path.exists('build')\n"})
        self.git("rm", "-q", "build/deep/old.py")
        self.write(".gitignore", "build/\n")
        self.write("z.py", "v = 1\n")
        self.git("add", "-A")
        self.assertEqual(self.verdicts()[1],
                         {".gitignore:1": "UNNOTICED", "build/deep/old.py:1": "noticed", "z.py:1": "UNNOTICED"})

    def test_empty_directory_made_by_setup_survives_a_restored_file(self):
        self.commit({"build/old.py": "old\n", "z.py": "v = 0\n",
                     "check.py": "import os\nassert os.path.isdir('build')\n"})
        self.git("rm", "-q", "build/old.py")
        self.write(".gitignore", "build/\n")
        self.write("z.py", "v = 1\n")
        self.git("add", "-A")
        self.assertEqual(self.verdicts("--setup", "mkdir -p build")[1],
                         {".gitignore:1": "UNNOTICED", "build/old.py:1": "UNNOTICED", "z.py:1": "UNNOTICED"})

    def test_command_itself_in_the_checkout_is_warned_about(self):
        self.commit({"check.sh": "#!/bin/sh\n", "m.py": "v = 0\n"})
        (self.root / "check.sh").chmod(0o755)
        self.commit()
        self.write("m.py", "v = 1\n")
        result = self.unhunk(command=(str(self.root / "check.sh"),))
        self.assertIn("check.sh is in your checkout", result.stderr)

    def test_argument_pointing_into_the_checkout_is_warned_about(self):
        self.commit({"check.py": "", "m.py": "v = 0\n"})
        self.write("m.py", "v = 1\n")
        result = self.unhunk(command=(PY, str(self.root / "check.py")))
        self.assertIn("is in your checkout", result.stderr)

    def test_snapshot_failure_and_tmpdir_inside_the_repository_exit_2(self):
        self.commit({"check.py": "", "m.py": "v = 0\n"})
        self.write("m.py", "v = 1\n")
        inside = self.unhunk(env={"TMPDIR": str(self.root)})
        self.assertEqual(inside.returncode, 2)
        self.assertIn("inside your repository", inside.stderr)
        self.commit()
        self.git("checkout", "-q", "-b", "side", "HEAD~1")
        self.commit({"m.py": "v = 2\n"})
        # git stash cannot record a merge conflict; falling back to HEAD would drop the edits.
        subprocess.run(["git", "merge", "main"], cwd=self.root, capture_output=True)
        result = self.unhunk()
        self.assertEqual(result.returncode, 2)
        self.assertIn("git stash failed", result.stderr)

    def test_file_replaced_by_a_directory_gets_no_verdict(self):
        self.commit({"thing": "one\n", "check.py": ""})
        (self.root / "thing").unlink()
        self.commit({"thing/part.py": "p = 1\n"})
        result, report = self.report("--base", "HEAD~1")
        self.assertEqual([h["path"] for h in report["hunks"]], ["thing/part.py"])
        self.assertIn("cannot remove", report["skipped"][0]["reason"])

    def test_shallow_repository(self):
        self.commit({"calc.py": CALC, "check.py": CHECK_DOUBLE})
        self.commit()
        shallow = self.tmp.parent / "shallow"
        self.git("clone", "-q", "--depth", "1", f"file://{self.root}", str(shallow))
        (shallow / "calc.py").write_text(CALC_NEW)
        self.assertEqual(self.verdicts(cwd=shallow)[0], 1)

    def test_ctrl_c_kills_children_and_cleans_up(self):
        pidfile = self.tmp.parent / "pid"
        self.commit({"slow.py": "SLOW = False\n", "check.py": (
            "import os, time\nfrom slow import SLOW\n"
            "if SLOW is False:\n"
            f"    open({str(pidfile)!r} + '.part', 'w').write(str(os.getpid()))\n"
            f"    os.rename({str(pidfile)!r} + '.part', {str(pidfile)!r})\n"
            "    time.sleep(60)\n")})
        self.write("slow.py", "SLOW = True\n")
        process = subprocess.Popen([PY, UNHUNK, "--", PY, "check.py"], cwd=self.root,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 20
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=20)
        self.assertEqual(process.returncode, 130)
        self.assertEqual(os.listdir(self.tmp), [])
        self.assertFalse(alive(int(pidfile.read_text())))

    def test_never_writes_through_a_symlink_out_of_the_copy(self):
        outside = self.tmp.parent / "outside"
        outside.mkdir()
        self.commit({"d/x.py": "x = 1\n", "check.py": ""})
        (self.root / "d/x.py").unlink()
        (self.root / "d").rmdir()
        (self.root / "d").symlink_to(outside)
        self.commit()
        _result, report = self.report("--base", "HEAD~1")
        self.assertEqual(os.listdir(outside), [])
        self.assertIn(("d/x.py:1", True), [(s["path"], "cannot remove" in s["reason"]) for s in report["skipped"]])

    def test_restored_script_is_executable_and_names_are_safe_to_print(self):
        self.commit({"run.sh": "#!/bin/sh\n", "check.py": "import os\nassert not os.access('run.sh', os.X_OK)\n"})
        (self.root / "run.sh").chmod(0o755)
        self.commit()
        (self.root / "run.sh").unlink()
        self.write("esc\x1b[2J.py", "v = 1\n")
        self.git("add", "-A")
        result = self.unhunk("--base", "HEAD")
        self.assertIn("noticed       run.sh:1", result.stdout)
        self.assertNotIn("\x1b", result.stdout)

    def test_bytecode_cleanup_stays_inside_the_copy(self):
        self.commit({"a.py": "a = 1\n", "check.py": "from a import a\nassert a == 2\n", ".gitignore": "__pycache__\n"})
        self.write("a.py", "a = 2\n")
        self.write("__pycache__/a.cpython-311.pyc", "mine")
        self.report("--setup", 'ln -s "$UNHUNK_SOURCE/__pycache__" __pycache__')
        self.assertTrue((self.root / "__pycache__/a.cpython-311.pyc").exists())

    def test_setup_permissions_survive_between_hunks(self):
        self.commit({"a.cfg": "1\n\n\n1\n", "check.py": "import os\nassert os.access('run.sh', os.X_OK)\n", "run.sh": "#!/bin/sh\n"})
        self.write("a.cfg", "2\n\n\n2\n")
        _, report = self.report("--setup", "chmod +x run.sh")
        self.assertEqual([h["verdict"] for h in report["hunks"]], ["UNNOTICED", "UNNOTICED"])

    def test_a_missing_index_stays_missing(self):
        self.commit({"a.py": "a = 1\n", "check.py": ""})
        self.commit({"a.py": "a = 2\n"})
        (self.root / ".git/index").unlink()
        self.unhunk("--base", "HEAD~1")
        self.assertFalse((self.root / ".git/index").exists())

    def test_intent_to_add_files_are_included(self):
        self.commit({"a.py": "a = 1\n", "check.py": "from new import b\n"})
        self.write("new.py", "b = 1\n")
        self.git("add", "-N", "new.py")
        index = (self.root / ".git/index").read_bytes()
        _, report = self.report()
        self.assertEqual([(h["path"], h["verdict"]) for h in report["hunks"]], [("new.py", "noticed")])
        self.assertEqual((self.root / ".git/index").read_bytes(), index)

    def test_an_untrusted_result_exits_2_even_with_unnoticed_hunks(self):
        counter = self.tmp.parent / "runs"
        self.commit({"a.py": "a = 1\n\n\nb = 1\n", "check.py": (
            f"import os\nwith open({str(counter)!r}, 'a') as f: f.write('x')\n"
            f"assert os.path.getsize({str(counter)!r}) <= 2\n")})
        self.write("a.py", "a = 2\n\n\nb = 2\n")
        result, report = self.report()
        self.assertEqual([h["verdict"] for h in report["hunks"]], ["UNNOTICED", "noticed"])
        self.assertEqual(result.returncode, 2)

    def test_linked_worktree(self):
        self.commit({"calc.py": CALC, "check.py": CHECK_DOUBLE})
        linked = self.tmp.parent / "linked"
        self.git("worktree", "add", "-q", "-b", "feature", str(linked))
        (linked / "calc.py").write_text(CALC_NEW)
        self.assertEqual(self.verdicts(cwd=linked), (1, {"calc.py:2": "noticed", "calc.py:6": "UNNOTICED"}))


if __name__ == "__main__":
    unittest.main()
