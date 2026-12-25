"""End to end: verdicts and exit codes."""

import json
import os
import subprocess
import sys
import unittest

from tests.repo import UNHUNK, RepoTest

PY = sys.executable
CALC = "def double(x):\n    return x\n\n\ndef other():\n    return 0\n"
CALC_NEW = "def double(x):\n    return x * 2\n\n\ndef other():\n    return 1\n"
CHECK_DOUBLE = "from calc import double\nassert double(2) == 4\n"


class CommandTest(RepoTest):
    """Runs unhunk as a user would."""

    def unhunk(self, *options, command=(PY, "check.py"), cwd=None, env=None):
        return subprocess.run(
            [PY, UNHUNK, *options, "--", *command], cwd=cwd or self.root, env={**os.environ, **(env or {})},
            capture_output=True, text=True, timeout=50,
        )
    def report(self, *options, **kwargs):
        result = self.unhunk("--json", *options, **kwargs)
        self.assertTrue(result.stdout, result.stderr)
        self.assertEqual(os.listdir(self.tmp), [], "temporary directory left behind")
        return result, json.loads(result.stdout)

    def verdicts(self, *options, **kwargs):
        result, report = self.report(*options, **kwargs)
        return result.returncode, {f"{h['path']}:{h['line']}": h["verdict"] for h in report["hunks"]}


class VerdictTest(CommandTest):
    def test_two_hunks_one_tested(self):
        self.commit({"calc.py": CALC, "check.py": CHECK_DOUBLE})
        self.write("calc.py", CALC_NEW)
        self.assertEqual(self.verdicts(), (1, {"calc.py:2": "noticed", "calc.py:6": "UNNOTICED"}))
        text = self.unhunk()
        self.assertIn("UNNOTICED calc.py:6\n  -    return 0\n  +    return 1\n", text.stdout)
        self.assertIn("1 of 2 hunks went unnoticed (1 noticed", text.stdout)
        self.assertIn("without --build, a compile error counts as noticed", text.stdout)
        self.assertNotIn("\x1b[", text.stdout)

    def test_all_tested_exits_0(self):
        self.commit({"calc.py": CALC, "check.py": CHECK_DOUBLE})
        self.write("calc.py", CALC.replace("return x", "return x * 2"))
        self.assertEqual(self.verdicts(), (0, {"calc.py:2": "noticed"}))

    def test_wiring_only_the_call_site_is_unnoticed(self):
        self.commit({"app.py": "def greet(name):\n    return name\n", "helper.py": "",
                     "check.py": "import app\n"})
        self.write("helper.py", "def shout(s):\n    return s.upper()\n")
        self.write("app.py", "def greet(name):\n    from helper import shout\n    return shout(name)\n")
        self.write("check.py", "from helper import shout\nimport app\nassert shout('a') == 'A'\n")
        self.git("add", "-A")
        code, verdicts = self.verdicts("--exclude", "check.py")
        self.assertEqual((code, verdicts), (1, {"app.py:2": "UNNOTICED", "helper.py:1": "noticed"}))

    def test_new_deleted_and_added_hunks_are_removed_exactly(self):
        base = {
            "gone.py": b"x = 1\r\ny = '\xe9'", "d\xefr name/mod.py": b"a = 1\nb = 2\n", "tail.py": b"t = 1",
        }
        self.commit({**base, ".gitattributes": "eol.py text eol=crlf\n", "eol.py": "e = 1\ne2 = 2\n"})
        for path in ("eol.py",):
            (self.root / path).unlink()
            self.git("checkout", path)
        (self.root / "gone.py").unlink()
        self.write("d\xefr name/mod.py", "a = 1\nnew = 3\nb = 2\n")
        self.write("tail.py", "t = 2\n")
        self.write("eol.py", "e = 1\r\ne2 = 3\r\n")
        self.write("fresh/added.py", "z = 1\n")
        self.git("add", "-A")
        # The command records the bytes it saw, outside the copy, then passes.
        seen = self.tmp.parent / "seen.jsonl"
        self.write("check.py", (
            "import json, os\n"
            "paths = ['gone.py', 'd\\xefr name/mod.py', 'tail.py', 'fresh/added.py', 'eol.py']\n"
            "state = {p: open(p, 'rb').read().decode('latin1') if os.path.exists(p) else None for p in paths}\n"
            f"open({str(seen)!r}, 'a').write(json.dumps(state) + '\\n')\n"
        ))
        self.git("add", "check.py")
        result = self.unhunk("--exclude", "check.py")
        self.assertEqual(result.returncode, 1, result.stderr)
        baseline, *runs = [json.loads(line) for line in seen.read_text().splitlines()]
        changed = {}
        for run in runs:
            different = [path for path in run if run[path] != baseline[path]]
            self.assertEqual(len(different), 1, "each run removes one hunk and keeps the others")
            changed[different[0]] = run[different[0]]
        self.assertEqual(changed, {
            "gone.py": base["gone.py"].decode("latin1"),
            "d\xefr name/mod.py": "a = 1\nb = 2\n",
            "tail.py": "t = 1",
            "fresh/added.py": None,
            "eol.py": "e = 1\r\ne2 = 2\r\n",
        })

    def test_same_size_edit_is_noticed(self):
        # The command pins the mtime, as if checkout and edit fell in the same second. Then only
        # the source size and mtime tell Python whether --setup's bytecode is stale: both match.
        self.commit({"v.py": "x = 1\n", "w.py": "y = 1\n", "check.py": (
            "import os\n"
            "assert os.environ['PYTHONDONTWRITEBYTECODE'] == '1'\n"
            "os.utime('v.py', (1000, 1000)); os.utime('w.py', (1000, 1000))\n"
            "from v import x\nfrom w import y\nassert x == 2 and y == 2\n")})
        self.write("v.py", "x = 2\n")
        self.write("w.py", "y = 2\n")
        setup = (f"{PY} -c 'import os, py_compile\n"
                 "for f in (\"v.py\", \"w.py\"): os.utime(f, (1000, 1000)); py_compile.compile(f)'")
        self.assertEqual(self.verdicts("--setup", setup), (0, {"v.py:1": "noticed", "w.py:1": "noticed"}))

    def test_build_separates_did_not_build(self):
        self.commit({"calc.py": "def f():\n    return 1\n", "check.py": "import calc\n"})
        self.write("calc.py", "import os\ndef f():\n    return os.sep\n")
        self.write("check.py", "import calc\ncalc.f()\n")
        self.git("add", "-A")
        build = f"{PY} -c 'import calc; calc.f()'"
        self.assertEqual(self.verdicts("--build", build, "--exclude", "check.py"),
                         (1, {"calc.py:1": "did not build", "calc.py:3": "UNNOTICED"}))
        self.assertEqual(self.verdicts("--exclude", "check.py")[1]["calc.py:1"], "noticed")

    def test_parallel_gives_the_same_verdicts(self):
        files = {f"m{i}.py": "v = 0\n" for i in range(6)}
        self.commit({**files, "check.py": "from m0 import v as a\nfrom m3 import v as b\nassert a == b == 1\n"})
        for path in files:
            self.write(path, "v = 1\n")
        serial = self.verdicts()
        self.assertEqual(serial, (1, {f"m{i}.py:1": "noticed" if i in (0, 3) else "UNNOTICED" for i in range(6)}))
        self.assertEqual(self.verdicts("-j", "3"), serial)

    def test_runs_in_the_same_subdirectory(self):
        self.commit({"sub/calc.py": CALC, "sub/check.py": CHECK_DOUBLE})
        self.write("sub/calc.py", CALC_NEW)
        self.assertEqual(self.verdicts(cwd=self.root / "sub")[1],
                         {"sub/calc.py:2": "noticed", "sub/calc.py:6": "UNNOTICED"})

    def test_warns_when_nothing_is_noticed(self):
        self.commit({"calc.py": CALC, "check.py": ""})
        self.write("calc.py", CALC_NEW)
        self.assertIn("may be testing your checkout", self.unhunk().stdout)

    def test_split_finds_the_untested_function(self):
        self.commit({"check.py": ""})
        self.write("new.py", "def used():\n    return 1\n\n\ndef unused():\n    return 2\n")
        self.write("check.py", "from new import used\nassert used() == 1\n")
        self.git("add", "-A")
        self.assertEqual(self.verdicts("--exclude", "check.py")[1], {"new.py:1": "noticed"})
        self.assertEqual(self.verdicts("--split", "--exclude", "check.py"),
                         (1, {"new.py:1": "noticed", "new.py:5": "UNNOTICED"}))


if __name__ == "__main__":
    unittest.main()
